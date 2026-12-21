const state = { loaded: new Set(), controllers: new Map(), timers: new Map() };
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const svgNS = "http://www.w3.org/2000/svg";
const missingDirectionalFlowMessage = "Detailed directional flow breakdown is unavailable for this slot.";
const unconfiguredPowerSignsMessage = "Power sign conventions are not configured, so normalized import/export and charge/discharge values are unavailable.";

function apiUrl(path, params = {}) {
  const url = new URL(`api/v1/${path}`, document.baseURI);
  Object.entries(params).forEach(([key, value]) => value != null && url.searchParams.set(key, value));
  return url;
}

async function request(key, path, params = {}) {
  state.controllers.get(key)?.abort();
  const controller = new AbortController();
  state.controllers.set(key, controller);
  try {
    const response = await fetch(apiUrl(path, params), { signal: controller.signal, cache: "no-store" });
    const payload = await response.json();
    controller.signal.throwIfAborted();
    if (!response.ok) throw new Error(payload?.error?.message || "Dashboard data is unavailable.");
    return payload;
  } finally {
    if (state.controllers.get(key) === controller) state.controllers.delete(key);
  }
}

function localTime(value) {
  return value ? new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short", timeZone: "Australia/Brisbane" }).format(new Date(value)) : "Unavailable";
}

function number(value, digits = 1) { return value == null ? "Unavailable" : (Math.abs(Number(value)) < 0.5 * 10 ** -digits ? 0 : Number(value)).toLocaleString(undefined, { maximumFractionDigits: digits }); }
function power(value) { return value == null ? "Unavailable" : `${number(value / 1000, 2)} kW`; }
function energy(value) { return value == null ? "Unavailable" : `${number(value, 2)} kWh`; }
function price(value) { return value == null ? "Unavailable" : `${number(value, 3)} AUD/kWh`; }
function money(value) { return value == null ? "Unavailable" : `${number(value, 3)} AUD`; }
function percent(value) { return value == null ? "Unavailable" : `${number(value, 1)}%`; }
function age(seconds) { if (seconds == null) return "Unavailable"; if (seconds < 60) return `${Math.round(seconds)} sec`; return `${Math.round(seconds / 60)} min`; }
function yesNoUnknown(value, yes, no) { return value == null ? "Unknown" : value ? yes : no; }
function safeText(value) {
  const text = value == null || value === "" ? "Unavailable" : String(value);
  return text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function isNumeric(value) { return typeof value === "number" && Number.isFinite(value); }
function absolute(value) { return isNumeric(value) ? Math.abs(value) : null; }

function availabilityLabel(state) {
  const labels = {
    "not-stored": "Not stored",
    unavailable: "Unavailable in this run",
    "not-calculated": "Not calculated",
  };
  return `<span class="availability availability-${state}">${labels[state]}</span>`;
}

function setState(selector, message, kind = "") {
  const node = $(selector); if (!node) return;
  node.textContent = message; node.className = `state-message ${kind}`.trim();
}

function definition(entries) {
  return `<dl class="definition-grid">${entries.map(([term, value, state]) => `<dt>${safeText(term)}</dt><dd>${state && state !== "available" ? availabilityLabel(state) : safeText(value)}</dd>`).join("")}</dl>`;
}

function reserveRow(term, value, formatter = String) {
  return value == null || value === "" ? [term, null, "unavailable"] : [term, formatter(value), "available"];
}

function notStoredRow(term) { return [term, null, "not-stored"]; }

function directionalState(importValue, exportValue, importLabel, exportLabel) {
  if (!isNumeric(importValue) && !isNumeric(exportValue)) return "Unavailable";
  if (importValue > 0) return `${importLabel} ${power(importValue)}`;
  if (exportValue > 0) return `${exportLabel} ${power(exportValue)}`;
  return "Idle";
}

async function loadStatus() {
  try {
    const data = await request("status", "status");
    const values = { collector: data.collector_status, database: data.database_status, home_assistant: data.home_assistant_status };
    Object.entries(values).forEach(([key, value]) => {
      const node = $(`[data-status="${key}"]`); const label = key === "home_assistant" ? "Home Assistant" : key === "database" ? "PostgreSQL" : "Collector";
      node.textContent = `${label} · ${value}`; node.className = value === "healthy" ? "ok" : "bad";
    });
    const ageNode = $('[data-status="age"]'); ageNode.textContent = `Last update · ${age(data.observation_age_seconds)} ago`; ageNode.className = data.observation_age_seconds != null && data.observation_age_seconds <= 900 ? "ok" : "bad";
  } catch (error) { if (error.name === "AbortError") return; setState("#overview-state", error.message, "error-state"); }
}

function kpi(label, value, detail) { return `<article class="kpi"><p class="label">${label}</p><div class="value">${value}</div><p class="detail">${detail}</p></article>`; }

async function loadLive() {
  try {
    const data = await request("live", "live");
    if (!data.available) {
      setState("#overview-state", "No stored observation is available.");
      $("#kpis").innerHTML = '<div class="empty-state">Waiting for the first persisted observation.</div>';
      $("#energy-flow").innerHTML = '<div class="empty-state flow-empty">Waiting for normalized flow data.</div>';
      $("#flow-note").textContent = missingDirectionalFlowMessage;
      $("#overview-ev").querySelector(".loading-block")?.replaceWith(Object.assign(document.createElement("div"), { className: "empty-state", textContent: "Waiting for the first persisted observation." }));
      return;
    }
    setState("#overview-state", `Stored slot ${localTime(data.slot_utc)}`);
    $("#latest-data").textContent = `Latest stored slot ${localTime(data.slot_utc)}`;
    const gridState = directionalState(data.grid_import_power_w, data.grid_export_power_w, "Import", "Export");
    const batteryState = directionalState(data.battery_charge_power_w, data.battery_discharge_power_w, "Charge", "Discharge");
    const unavailableMetric = '<span class="metric-unavailable">Not available</span>';
    $("#kpis").innerHTML = [
      kpi("Battery SOC", percent(data.battery_soc_percent), energy(data.battery_energy_estimate_kwh)),
      kpi("Solar generation", power(data.pv_power_w), "Latest persisted PV power"),
      kpi("House load", power(data.house_consumption_w), `Baseline ${power(data.baseline_house_consumption_w)}`),
      kpi("Grid", gridState === "Unavailable" ? unavailableMetric : gridState, `Raw ${power(data.grid_power_w)}`),
      kpi("Battery flow", batteryState === "Unavailable" ? unavailableMetric : batteryState, safeText(data.battery_mode)),
      kpi("Amber buy", price(data.amber_buy_price_aud_per_kwh), "Import price"),
      kpi("Amber sell", price(data.amber_sell_price_aud_per_kwh), "Export price"),
      kpi("Balance residual", data.energy_balance_residual_w == null ? unavailableMetric : power(data.energy_balance_residual_w), data.energy_balance_residual_w == null ? "Not available for this slot" : data.flow_health?.healthy == null ? "Flow health not available" : `Flow health ${data.flow_health.healthy ? "healthy" : "unhealthy"}`),
    ].join("");
    const confidence = data.sign_convention_confidence;
    const confidenceUnconfirmed = confidence == null || ["unknown", "unconfirmed"].includes(String(confidence).toLowerCase());
    $("#flow-confidence").textContent = confidenceUnconfirmed ? "Signs unconfirmed" : `Signs ${confidence}`;
    $("#flow-confidence").className = `badge ${confidenceUnconfirmed ? "badge-muted" : "badge-safe"}`;
    const flows = [
      ["Grid → Home", data.grid_import_power_w],
      ["Home → Grid", data.grid_export_power_w],
      ["Grid → Battery", data.battery_charge_power_w],
      ["Battery → Home/Grid", data.battery_discharge_power_w],
    ];
    const availableFlows = flows.filter(([, value]) => isNumeric(value));
    const missingFlowCount = flows.length - availableFlows.length;
    $("#energy-flow").innerHTML = `
      <div class="flow-node solar"><strong>${power(data.pv_power_w)}</strong><span>Solar</span></div>
      <div class="flow-node battery"><strong>${percent(data.battery_soc_percent)}</strong><span>Battery</span></div>
      <div class="flow-node home"><strong>${power(data.house_consumption_w)}</strong><span>Home</span></div>
      <div class="flow-node grid"><strong>${gridState === "Unavailable" ? "—" : gridState}</strong><span>Grid</span></div>
      ${availableFlows.length ? `<div class="flow-labels">${availableFlows.map(([label, value]) => `<span class="flow-label ${value > 0 ? "" : "inactive"}">${label} · ${power(value)}</span>`).join("")}</div>` : ""}`;
    $("#flow-note").textContent = missingFlowCount === flows.length
      ? data.sign_convention_status === "unconfirmed" ? unconfiguredPowerSignsMessage : missingDirectionalFlowMessage
      : missingFlowCount
        ? "Some detailed directional flow values are unavailable for this slot."
        : "Directions use persisted normalized flow fields.";
    const evCard = $("#overview-ev");
    evCard.querySelector(".loading-block")?.remove(); evCard.querySelector("dl")?.remove(); evCard.querySelector(".empty-state")?.remove(); evCard.querySelector(".ev-help")?.remove();
    const freshness = $("#ev-freshness");
    if (!data.ev_vehicle_configured) {
      freshness.textContent = "Disabled"; freshness.className = "badge badge-muted";
      evCard.insertAdjacentHTML("beforeend", '<div class="empty-state">Vehicle telemetry is disabled or not configured.</div>');
    } else {
      freshness.textContent = data.ev_telemetry_fresh ? "Fresh" : data.ev_vehicle_status === "stale" ? "Stale" : "Unavailable";
      freshness.className = `badge ${data.ev_telemetry_fresh ? "badge-safe" : "badge-muted"}`;
      evCard.insertAdjacentHTML("beforeend", definition([
        ["Vehicle SOC", percent(data.ev_vehicle_soc_percent)],
        ["Location", yesNoUnknown(data.ev_at_home, "At home", "Away")],
        ["Connection", yesNoUnknown(data.ev_plugged_in, "Plugged in", "Unplugged")],
        ["Charging", yesNoUnknown(data.ev_charging_active, "Charging", "Not charging")],
        ["Vehicle cloud", yesNoUnknown(data.ev_vehicle_online, "Online", "Offline")],
        ["Telemetry age", age(data.ev_telemetry_age_seconds)],
        ["Vehicle battery power (raw)", power(data.ev_vehicle_battery_power_w_raw)],
      ]));
      evCard.insertAdjacentHTML("beforeend", '<p class="ev-help">Vehicle battery power is vehicle-side/raw telemetry and is not treated as charger AC demand.</p>');
    }
  } catch (error) { if (error.name === "AbortError") return; setState("#overview-state", error.message, "error-state"); }
}

async function loadReserve() {
  try {
    const data = await request("reserve", "reserve/latest");
    const summary = $("#overview-reserve"); const content = $("#reserve-content");
    summary.querySelector(".loading-block")?.remove(); summary.querySelector("dl")?.remove(); summary.querySelector(".empty-state")?.remove();
    if (!data.available) {
      summary.querySelector(".advisory").insertAdjacentHTML("beforebegin", `<div class="empty-state">${safeText(data.message)}</div>`);
      setState("#reserve-state", data.message); content.innerHTML = '<div class="panel empty-state schema-notice">No persisted reserve result exists. The dashboard did not run the estimator.</div>'; return;
    }
    const confidence = data.confidence?.rating || data.confidence?.level || data.confidence?.confidence;
    const completeAudit = (data.persisted_fields || []).includes("recommended_reserve_kwh");
    const tierUsage = Object.entries(data.forecast_tier_counts || {}).map(([key, value]) => `${key}: ${value}`).join(", ");
    const storedFields = (data.persisted_fields || []).map(field => field.replaceAll("_", " ")).join(", ");
    const summaryBody = definition([
      reserveRow("Calculated", data.calculation_timestamp_utc, localTime),
      reserveRow("Capacity-capped reserve", data.capacity_capped_reserve_kwh, energy),
      reserveRow("Confidence", confidence),
      reserveRow("Next boundary", data.horizon_end_utc, localTime),
    ]);
    summary.querySelector(".advisory").insertAdjacentHTML("beforebegin", summaryBody);
    setState("#reserve-state", completeAudit ? `Complete advisory reserve audit associated with forecast run ${data.forecast_run_id}.` : `Legacy partial reserve forecast run ${data.forecast_run_id}.`);
    const sections = completeAudit ? [
      ["Battery", "Stored battery state at the evaluation timestamp.", [reserveRow("SOC", data.battery_soc_percent, percent), reserveRow("Estimated energy", data.battery_energy_estimate_kwh, energy), reserveRow("Tradable energy", data.potentially_tradable_energy_kwh, energy)]],
      ["Demand", "Existing estimator demand components.", [reserveRow("Expected household", data.expected_household_demand_kwh, energy), reserveRow("Expected EV", data.expected_ev_demand_kwh, energy), reserveRow("State source", data.state_source)]],
      ["Reserve", "Complete advisory requirement and readiness.", [reserveRow("Technical minimum", data.technical_reserve_kwh, energy), reserveRow("Emergency", data.emergency_reserve_kwh, energy), reserveRow("Uncertainty", data.uncertainty_buffer_kwh, energy), reserveRow("Gross requirement", data.gross_reserve_requirement_kwh, energy), reserveRow("Recommended", data.recommended_reserve_kwh, energy), reserveRow("Current shortfall", data.current_reserve_shortfall_kwh, energy), ["Ready for manual review", data.readiness ? "Yes" : "No", "available"]]],
      ["Opportunity", "Persisted candidate and effective reserve boundary.", [reserveRow("State", data.opportunity_state), reserveRow("First candidate", data.first_candidate?.expected_start_local, localTime), reserveRow("Effective boundary", data.effective_boundary?.expected_start_local, localTime), reserveRow("Horizon end", data.horizon_end_utc, localTime)]],
      ["Confidence", "Calibration evidence is diagnostic only and does not alter reserve arithmetic.", [reserveRow("Overall", confidence), reserveRow("Vehicle SOC (context only)", data.ev_vehicle_soc_percent, percent), reserveRow("Forecast calibration", data.forecast_calibration_status), reserveRow("Linked identity matches", data.linked_forecast_identity_matches_calibration ? "Yes" : "No"), reserveRow("WAPE", data.calibration_wape_percent, percent), reserveRow("Signed energy error", data.calibration_signed_energy_error_kwh, energy), reserveRow("P90 / P95 underforecast", `${energy(data.empirical_underforecast_p90_kwh)} / ${energy(data.empirical_underforecast_p95_kwh)}`), reserveRow("Tradable calibration reason", data.tradable_calibration_reason)]],
      ["Persistence", "Complete v0.5.0 audit record.", [["Command issued", "No", "available"], ["Complete estimate", "Stored", "available"]]],
    ] : [
      ["Battery", "Battery state was not part of the persisted reserve-result record.", [notStoredRow("SOC"), notStoredRow("Estimated energy"), notStoredRow("Tradable energy")]],
      ["Demand", "Only demand values recorded with this forecast run can be shown.", [reserveRow("Expected household", data.expected_household_demand_kwh, energy), notStoredRow("Expected EV"), reserveRow("State source", data.state_source)]],
      ["Reserve", "Stored reserve requirements remain advisory.", [reserveRow("Gross requirement", data.gross_reserve_requirement_kwh, energy), reserveRow("Capacity-capped", data.capacity_capped_reserve_kwh, energy), notStoredRow("Readiness")]],
      ["Opportunity", "Opportunity reasoning is not stored by the current schema.", [reserveRow("Horizon start", data.horizon_start_utc, localTime), reserveRow("Effective boundary", data.horizon_end_utc, localTime), notStoredRow("Opportunity details")]],
      ["Confidence", "Vehicle SOC is context only and does not change the reserve algorithm.", [reserveRow("Overall", confidence), reserveRow("Tier usage", tierUsage), reserveRow("Vehicle SOC (context only)", data.ev_vehicle_soc_percent, percent)]],
      ["Persistence", "The complete ReserveEstimate output is not stored by the current schema.", [reserveRow("Stored fields", storedFields), ["Command issued", "No", "available"], ["Full estimate", null, "not-stored"]]],
    ];
    const calibrationWarning = data.calibration_warning ? `<aside class="panel schema-notice" role="note"><strong>Forecast calibration: ${safeText(data.forecast_calibration_status)}</strong><p>${safeText(data.calibration_warning)}</p></aside>` : "";
    content.innerHTML = `${calibrationWarning}<aside class="panel schema-notice" role="note"><strong>${completeAudit ? "Complete advisory audit" : "Legacy stored result coverage"}</strong><p>${completeAudit ? "The complete typed estimator output is persisted separately from immutable forecast values." : "Missing stored values are labelled separately from fields the legacy schema did not store."}</p></aside>${sections.map(([title, help, rows]) => `<article class="panel reserve-card"><h3>${title}</h3><p class="section-help">${help}</p>${definition(rows)}</article>`).join("")}`;
  } catch (error) { if (error.name === "AbortError") return; setState("#reserve-state", error.message, "error-state"); }
}

async function loadShadowOverview() {
  const target = $("#overview-shadow");
  try {
    const data = await request("shadow-overview", "decisions/latest");
    target.querySelector(".loading-block")?.remove(); target.querySelector(".shadow-body")?.remove();
    const body = document.createElement("div"); body.className = "shadow-body";
    if (!data.available) {
      body.innerHTML = `<div class="empty-state">${safeText(data.message)}</div><div class="no-command-banner">Shadow only &mdash; no command issued</div>`;
    } else {
      const decision = data.decision; const selected = (decision.candidates || []).find(item => item.action === decision.selected_action);
      body.innerHTML = `<div class="decision-action">${safeText(decision.selected_action || "No recommendation")}</div>${definition([
        ["Decision time", localTime(decision.created_at_utc)],
        ["Action window", decision.selected_start_utc ? `${localTime(decision.selected_start_utc)} - ${localTime(decision.selected_end_utc)}` : "Unavailable"],
        ["Expected energy", energy(absolute(decision.selected_battery_energy_kwh))],
        ["Expected gross value", money(decision.expected_gross_value_aud)],
        ["Reserve margin after", energy(selected?.reserve_margin_after_kwh)],
        ["Confidence", decision.confidence_rating],
        ["Reason", (decision.reason_codes_json || []).join(", ")],
      ])}<div class="no-command-banner">Shadow only &mdash; no command issued</div>${decision.non_hold_selection_enabled ? "" : '<p class="muted">Candidate analysis is active. Selected recommendation is forced to HOLD.</p>'}`;
    }
    target.append(body);
  } catch (error) { if (error.name === "AbortError") return;
    target.querySelector(".loading-block")?.remove();
    target.insertAdjacentHTML("beforeend", `<div class="error-state">${safeText(error.message)}</div>`);
  }
}

async function loadForecastActualCard() {
  const modeSelect = $("#forecast-card-mode");
  const target = $("#forecast-card-content");
  const mode = modeSelect.value || "live";
  target.className = "loading-block"; target.textContent = "Loading forecast comparison...";
  try {
    const data = await request("forecast-card", "forecast-comparison-card", { mode });
    target.className = "forecast-card-body"; target.innerHTML = "";
    if (data.empty_state) {
      target.innerHTML = `<div class="empty-state chart-empty"><strong>${safeText(data.empty_state.message)}</strong><span>The dashboard does not generate or select a different run.</span></div>`;
      return;
    }
    const metric = data.metrics; const coverage = data.coverage; const identity = data.identity;
    target.insertAdjacentHTML("beforeend", `${definition([
      ["Forecast run created", localTime(data.created_at_utc)],
      ["Forecast horizon", `${localTime(data.period_start_utc)} - ${localTime(data.period_end_utc)}`],
      ["Model version", identity.model_version], ["Alignment version", identity.alignment_version], ["Training policy", identity.training_policy],
      ["Elapsed actual coverage", `${coverage.eligible_actual_intervals} of ${coverage.matured_intervals} completed intervals (${percent(coverage.matured_actual_coverage_percent)})`],
      ["Forecast energy", energy(metric.forecast_energy_kwh)], ["Actual energy", energy(metric.actual_energy_kwh)],
      ["Signed energy error", energy(metric.signed_energy_error_kwh)], ["Error sign", "Actual minus forecast"],
      ["MAE", power(metric.mae_w)], ["Bias", power(metric.bias_w)], ["WAPE", percent(metric.wape_percent)], ["Calibration", data.calibration_status],
    ])}<p class="muted">${safeText(metric.period_label)}. Future actuals remain missing.</p>`);
    if (coverage.observed_pending_score_intervals > 0) {
      target.insertAdjacentHTML("beforeend", '<p class="muted">Observed comparison; official scoring pending. Calibration uses stored scores.</p>');
    }
    if (data.uncertainty_status !== "stored_bounds") {
      target.insertAdjacentHTML("beforeend", '<p class="muted">Uncertainty bounds are not available for this model.</p>');
    }
    const points = data.points.map(point => ({
      timestamp_utc: point.period_start_utc, has_observation: true,
      expected: point.forecast_w, shadow: point.household_shadow_w, actual: point.actual_w, lower: point.lower_w, upper: point.upper_w,
      site: point.site_actual_w, ev: point.ev_adjustment_w, evNote: [point.ev_source, point.ev_context].filter(Boolean).join(" · "),
      actual_missing_reason: point.exclusion_reason || point.actual_missing_reason,
      actual_source: point.actual_source,
      series_available: { expected: true, actual: point.actual_eligible, lower: point.lower_w != null, upper: point.upper_w != null },
    }));
    const start = new Date(data.period_start_utc).getTime(); const end = new Date(data.period_end_utc).getTime(); const now = new Date(data.now_utc).getTime();
    const nowPercent = end > start ? (now - start) / (end - start) * 100 : null;
    const chart = makeChart("Forecast expected and actual household demand", "kW", [...householdSeries, ...(data.household_shadow ? [["Shadow forecast", "shadow"]] : []), ...(data.uncertainty_status === "stored_bounds" ? [["Forecast lower", "lower"], ["Forecast upper", "upper"]] : [])], points, value => value / 1000, "No comparable forecast and actual intervals are available.", { band: ["lower", "upper"], nowPercent: mode === "live" ? nowPercent : null });
    appendHouseholdContext(chart, data);
    target.append(chart);
  } catch (error) { if (error.name === "AbortError") return;
    target.className = "error-state"; target.textContent = error.message;
  }
}

function reserveMarginLabel(candidate, input) {
  if (candidate?.action !== "HOLD" || input?.calculation_version === "battery-shadow-evidence-v2") return "Reserve margin";
  return !input?.calculation_version ? "Legacy available energy (clamped)"
    : "Stored reserve value (unrecognised calculation)";
}

function solarHeadroomPanel(decision, review) {
  const plan = review || decision?.explanation_json?.solar_headroom;
  if (!plan) return "";
  const charge = plan.action === "CHARGE_EV";
  const sell = plan.action === "EXPORT_BATTERY";
  const adjusted = plan.refill_basis === "adjusted_solar";
  const amount = charge ? plan.next_ev_ac_kwh : plan.next_export_kwh;
  const action = charge ? "EV charging" : sell ? "Battery sale to the grid" : "Hold";
  const title = review && (charge || sell) && amount === 0 ? `Hold · ${action} possible later` : action;
  const labels = {
    morning_departure: "Morning departure",
    direct_solar_preferred: "Direct solar available",
    negative_feed_in: "Negative feed-in prices during surplus",
    solar_exceeds_storage_and_load: "Surplus after household use and storage",
    ev_unplugged: "EV unplugged",
    ev_only_export_disabled: "EV unplugged · battery sales excluded during EV commissioning",
    export_limit_unknown: "Site export limit unverified · curtailment and sale values unavailable",
    ev_need_unverified: "No confirmed EV energy request",
    vehicle_soc_target: "Using vehicle battery percentage",
    vehicle_soc_unverified: "Vehicle battery percentage missing or invalid",
    vehicle_target_reached: "Vehicle has reached the requested charge",
    vehicle_target_budget_exhausted: "No further EV energy available below the target",
    vehicle_telemetry_lag_allowance: "Allowed for charging since the last vehicle update",
    scheduled_departure: "Using the local departure schedule",
    ev_request_limits_target: "Remaining AC request limits this top-up",
    power_limits_unknown: "Unverified power limits",
    no_headroom_above_reserve: "No energy above reserve",
    insufficient_energy_until_solar: "Stored energy cannot cover the house until solar takes over",
    sustained_solar_surplus_missing: "No sustained solar surplus in the forecast",
    household_needs_grid_before_solar: "The house needs grid power before solar takes over",
    unallocated_ev_demand: "Outstanding EV demand while unplugged",
    reserve_components_unverified: "Missing or invalid minimum or backup reserve",
    recharge_target_missed: plan.adjusted_refill_cutoff_utc
      ? "Neither the standard nor the adjusted refill check passed"
      : "Refill by 4 pm is unlikely",
    no_energy_above_linked_reserve: "No energy above reserve",
    timed_solar_forecast_missing: "Missing solar intervals",
    current_observation_unverified: "Current five-minute reading unavailable or invalid",
    forecast_review_expired_or_early: "Review outside the forecast validity window",
    charging_or_idle_unknown: "Unverified charging state",
    charger_not_idle: "Charging could not be verified from direct charger readings",
    station_reading_unverified: "Direct charger power missing, stale or inconsistent",
    no_paid_morning_export_window: "No paid window without competing solar surplus",
    export_margin_insufficient: "Sale falls short of the margin after wear and other costs",
    export_value_below_threshold: "Total net sale value below the minimum",
    direct_charging_confirmed: "Direct charger readings confirm active charging",
    plug_state_unverified: "Unconfirmed EV connection",
    vehicle_timestamp_unverified: "Vehicle update missing or stale",
    calibration_evidence_insufficient: "Insufficient forecast history for calibration",
    forecast_identity_unverified: "Household forecast model could not be verified",
  };
  const reasons = [...plan.blockers, ...plan.reasons].map(reason => labels[reason] || reason.replaceAll("_", " "));
  const rows = [["Evaluated", localTime(plan.created_at_utc || decision.created_at_utc)]];
  if (plan.assumptions?.ev_only) rows.push(["Scope", "EV charging only · no battery sales"]);
  if (plan.assumptions?.ev_only && plan.policy_version === "solar-headroom-v8") {
    rows.push(["Forecast checks", "Calibration is informational for EV charging. Household cover and refill checks still apply."]);
  }
  if (review) {
    rows.push(["Household forecast issued", localTime(decision.created_at_utc)]);
    if (plan.next_review_utc) rows.push(["Review due", localTime(plan.next_review_utc)]);
    if ((charge || sell) && amount != null && plan.next_interval_start_utc) {
      const target = charge ? "EV (AC)" : "Export";
      rows.push([`${target} · five minutes from ${localTime(plan.next_interval_start_utc)}`, energy(amount)]);
    }
  }
  if (plan.reserve_stage) {
    const stages = {
      ordinary: "Ordinary solar forecast",
      daily_estimate_unavailable: "Daily estimate unavailable · ordinary floor retained",
      high_solar: "High solar forecast · sustained surplus through this review unconfirmed",
      measured_surplus: "High solar forecast · solar exceeded site load for 30 minutes",
    };
    rows.push(
      ["Solcast today", energy(plan.daily_solar_kwh)],
      ["Scenario floor", `${percent(plan.reserve_percent)} · ${energy(plan.reserve_kwh)}`],
      ["Reserve basis", stages[plan.reserve_stage] || "Unknown"],
      ["Linked technical / emergency reserves", `${energy(plan.technical_reserve_kwh)} / ${energy(plan.emergency_reserve_kwh)}`],
    );
    if (plan.surplus_first_slot_utc && plan.surplus_last_slot_utc) {
      rows.push(["Six measured slot starts", `${localTime(plan.surplus_first_slot_utc)} – ${localTime(plan.surplus_last_slot_utc)}`]);
    }
  } else if (plan.reserve_kwh != null) {
    rows.push(["Battery floor", energy(plan.reserve_kwh)]);
  }
  if (plan.solar_takeover_utc) rows.push(
    ["Solar covers the house (P10)", localTime(plan.solar_takeover_utc)],
    ["Household draw until solar", energy(plan.household_draw_kwh)],
    ["Stored energy needed at start", energy(plan.morning_required_kwh)],
    ["Spare before refill and price checks", energy(plan.morning_spare_kwh)],
    ["Refill deadline", localTime(plan.recharge_deadline_utc)],
  );
  if (plan.solar_p50_kwh != null) rows.push(
    ["Solar to deadline (P50)", energy(plan.solar_p50_kwh)],
    ["Excess without action", energy(plan.baseline_excess_kwh)],
    ["Exports at negative prices without action", energy(plan.negative_feed_in_kwh)],
  );
  if (plan.ready_by_utc) rows.push(["EV departure", localTime(plan.ready_by_utc)]);
  if (plan.ev_target_percent != null) {
    rows.push(["Vehicle charge / target", `${percent(plan.ev_soc_percent)} / ${percent(plan.ev_target_percent)}`]);
    if (plan.ev_target_budget_ac_kwh != null) rows.push(["EV energy available below target (AC)", energy(plan.ev_target_budget_ac_kwh)]);
    if (plan.ev_telemetry_allowance_kwh > 0) rows.push(["Charging allowance since vehicle update", energy(plan.ev_telemetry_allowance_kwh)]);
  }
  if (plan.adjusted_refill_cutoff_utc) {
    const share = plan.assumptions.refill_p50_weight;
    rows.push(
      [`Refill estimate from ${localTime(plan.refill_adjustment_start_utc)}`, `${percent(100 * (1 - share))} P10 + ${percent(100 * share)} P50`],
      ["Earlier target for extra energy use", localTime(plan.adjusted_refill_cutoff_utc)],
    );
    if (adjusted) rows.push(
      ["Stored at 4 pm if solar follows P10", energy(plan.p10_terminal_energy_kwh)],
      ["Stored energy shortfall versus baseline (P10)", energy(plan.p10_terminal_shortfall_kwh)],
    );
  }
  if (plan.ongoing_ac_kwh > 0) rows.push(["Already charging · AC energy allowed for this interval", energy(plan.ongoing_ac_kwh)]);
  if (plan.ev_shortfall_ac_kwh != null) rows.push(["Remaining EV need after tentative plan", energy(plan.ev_shortfall_ac_kwh)]);
  if (plan.windows.length) {
    rows.push([charge ? "Tentative EV total (AC)" : "Tentative battery export", energy(charge ? plan.ev_ac_kwh : plan.battery_export_kwh)]);
    if (charge) rows.push(["Direct solar (P10)", energy(plan.direct_solar_ac_kwh)], ["From battery (P10)", energy(plan.battery_to_ev_ac_kwh)]);
    rows.push(["Minimum stored / reserve", `${energy(plan.minimum_energy_kwh)} / ${energy(plan.reserve_kwh)}`],
      [adjusted ? "Recharge (adjusted estimate)" : "Recharge (P10)", localTime(plan.recharged_at_utc)],
      ["Avoided curtailment", energy(plan.avoided_curtailment_kwh)],
      [charge ? "Model value excluding EV energy benefit" : "Net model value after wear", money(plan.net_model_value_aud)]);
    if (sell && plan.battery_wear_aud != null) {
      rows.push(["Battery wear included in net value", money(plan.battery_wear_aud)],
        ["Net sale value with low solar (P10)", money(plan.p10_model_value_aud)]);
      if (adjusted) rows.push(["Net sale value with adjusted solar", money(plan.adjusted_model_value_aud)]);
    }
    for (const window of plan.windows) {
      rows.push([`Tentative · ${localTime(window.start_utc)} – ${localTime(window.end_utc)}`, energy(window.ac_kwh)]);
    }
  }
  return `<article class="panel solar-headroom"><p class="eyebrow">${review ? "Five-minute solar review" : "Historical morning scenario"}</p>
    <div class="quality-metric decision-action">${title}</div>
    <p class="muted">${safeText(reasons.join(" · "))}</p>${definition(rows)}
    <div class="no-command-banner">Simulation only &mdash; no command issued</div></article>`;
}

async function loadDecisions() {
  setState("#decisions-state", "Loading immutable shadow decisions and outcomes...");
  try {
    const [latest, history, outcomes] = await Promise.all([
      request("decision-latest", "decisions/latest"),
      request("decision-history", "decisions", { limit: 50 }),
      request("decision-outcomes", "decision-outcomes", { limit: 100 }),
    ]);
    if (!latest.available) {
      setState("#decisions-state", latest.message);
      $("#decision-current").innerHTML = `<article class="panel empty-state">${safeText(latest.message)}</article>`;
      $("#decision-candidates").innerHTML = '<div class="empty-state">No candidate analysis is stored.</div>';
      $("#decision-provenance").innerHTML = "";
    } else {
      const decision = latest.decision; const selected = (decision.candidates || []).find(item => item.action === decision.selected_action);
      setState("#decisions-state", `${safeText(decision.status)} decision at ${localTime(decision.decision_boundary_utc)}. No command was issued.`);
      $("#decision-current").innerHTML = [
        ["Current recommendation", decision.selected_action || "No recommendation", (decision.reason_codes_json || []).join(", ") || "No reason available"],
        ["Expected gross value", money(decision.expected_gross_value_aud), `Energy ${energy(absolute(decision.selected_battery_energy_kwh))}`],
        [reserveMarginLabel(selected, decision.input_snapshot_json), energy(selected?.reserve_margin_after_kwh), `Confidence ${decision.confidence_rating || "Unavailable"}`],
        ["Action window", decision.selected_start_utc ? `${localTime(decision.selected_start_utc)} - ${localTime(decision.selected_end_utc)}` : "Unavailable", "Advisory interval only"],
        ["Data and price", localTime(decision.input_snapshot_json?.observation_collected_at_utc), `Price horizon ${localTime(decision.price_horizon_end_utc)}`],
        ["Policy", decision.policy_version, `Assumptions ${decision.assumption_set_version}; calculation ${decision.input_snapshot_json?.calculation_version || "legacy"}`],
      ].map(([label, value, detail]) => `<article class="panel"><p class="eyebrow">${safeText(label)}</p><div class="quality-metric decision-action">${safeText(value)}</div><p class="muted">${safeText(detail)}</p>${label === "Current recommendation" ? '<div class="no-command-banner">Shadow only &mdash; no command issued</div>' : ""}</article>`).join("");
      $("#decision-candidates").innerHTML = `<div class="table-wrap"><table><thead><tr><th>Action</th><th>Feasible</th><th>Rank</th><th>Expected gross value</th><th>Battery energy</th><th>Reserve margin</th><th>Blocking reason</th><th>Warnings</th></tr></thead><tbody>${decision.candidates.map(item => `<tr><td>${safeText(item.action)}</td><td class="${item.feasible ? "candidate-feasible" : "candidate-blocked"}">${item.feasible ? "Yes" : "No"}</td><td>${item.candidate_rank ?? "&mdash;"}</td><td>${money(item.gross_incremental_value_aud)}</td><td>${energy(item.battery_energy_delta_kwh)}</td><td>${energy(item.reserve_margin_after_kwh)}${reserveMarginLabel(item, decision.input_snapshot_json).startsWith("Legacy") ? " (legacy clamped available energy)" : item.action === "HOLD" && decision.input_snapshot_json?.calculation_version !== "battery-shadow-evidence-v2" ? " (unrecognised calculation; semantics unavailable)" : ""}</td><td>${safeText((item.blocking_constraints_json || []).join(", ") || item.feasibility_reason)}</td><td>${safeText((item.warning_constraints_json || []).join(", ") || "None")}</td></tr>`).join("")}</tbody></table></div>`;
      const morning = [decision, ...(history.decisions || [])].find(row => row.explanation_json?.solar_headroom);
      const review = latest.solar_headroom_review;
      if (review || morning) $("#decision-current").innerHTML += solarHeadroomPanel(review ? decision : morning, review);
      const input = decision.input_snapshot_json || {}; const solar = input.solar || {}; const calibration = input.calibration || {};
      $("#decision-provenance").innerHTML = [
        ["Linked records", `Observation ${safeText(input.observation_slot_utc)}`, `Forecast ${decision.forecast_run_id}; reserve ${decision.reserve_run_id}`],
        ["Calibration identity", `${safeText(decision.model_version)} / ${safeText(decision.alignment_version)}`, `Policy ${decision.training_policy}; tradable ${decision.tradable_calibrated ? "yes" : "no"}`],
        ["Calibration gate", calibration.status || "Unavailable", (calibration.quality_blocks || []).join(", ") || "No quality block"],
        ["Price horizon", localTime(decision.price_horizon_end_utc), `Input hash ${String(decision.input_hash).slice(0, 12)}...`],
        ["Solcast context", `${energy(solar.p10_kwh)} / ${energy(solar.p50_kwh)} / ${energy(solar.p90_kwh)}`, `${solar.constraint_context || "Unavailable"}; confidence capped ${solar.confidence_limit || "low"}`],
        ["Assumptions", decision.assumption_set_version, `${decision.assumption_snapshot_json?.items?.length || 0} unit-explicit items`],
      ].map(([label, value, detail]) => `<article class="panel"><p class="eyebrow">${safeText(label)}</p><div class="quality-metric">${safeText(value)}</div><p class="muted">${safeText(detail)}</p></article>`).join("");
    }
    $("#decision-history").innerHTML = history.empty ? '<div class="empty-state">No shadow decision history is available.</div>' : `<div class="table-wrap"><table><thead><tr><th>Boundary</th><th>Selected</th><th>Expected gross value</th><th>Confidence</th><th>Status</th><th>Outcome</th></tr></thead><tbody>${history.decisions.map(item => `<tr><td>${localTime(item.decision_boundary_utc)}</td><td>${safeText(item.selected_action || "None")}</td><td>${money(item.expected_gross_value_aud)}</td><td>${safeText(item.confidence_rating)}</td><td>${safeText(item.status)}</td><td>${item.latest_outcome_scored_at_utc ? `Scored ${localTime(item.latest_outcome_scored_at_utc)}` : "Unscored"}</td></tr>`).join("")}</tbody></table></div>`;
    $("#decision-outcomes").innerHTML = outcomes.empty ? '<div class="empty-state">No decision interval has matured for outcome scoring yet.</div>' : `<div class="table-wrap"><table><thead><tr><th>Scored</th><th>Observed gross value</th><th>Slot coverage</th><th>Price coverage</th><th>Flow coverage</th><th>Decision comparison</th><th>Intervention</th></tr></thead><tbody>${outcomes.outcomes.map(item => `<tr><td>${localTime(item.scored_at_utc)}</td><td>${item.scoring_version === "battery-shadow-outcome-v2" ? money(item.observed_variable_energy_value_aud) : "Legacy estimate (unvalidated)"}</td><td>${percent(item.actual_coverage_percent)}</td><td>${percent(item.actual_price_coverage_percent)}</td><td>${percent(item.actual_energy_coverage_percent)}</td><td>Unavailable</td><td>${item.operator_intervention_possible ? `Possible (${safeText(item.operator_intervention_confidence)})` : "Not detected"}</td></tr>`).join("")}</tbody></table></div><p class="muted">Observed gross variable-energy value uses five-minute samples and requires complete flow and price evidence. It does not establish value versus HOLD. HOLD comparisons, hindsight, regret and simulated reserve safety are unavailable until a counterfactual model is validated. Legacy outcome estimates are retained for audit only.</p>`;
  } catch (error) { if (error.name === "AbortError") return;
    $(".solar-headroom")?.remove();
    setState("#decisions-state", error.message, "error-state");
  }
}

const chartDefinitions = [
  ["House and baseline", "Power (kW)", [["House", "house_consumption_w"], ["Baseline", "baseline_house_consumption_w"]], v => v / 1000],
  ["Solar generation", "Power (kW)", [["PV", "pv_power_w"]], v => v / 1000],
  ["Grid import / export", "Power (kW)", [["Import", "grid_import_power_w"], ["Export", "grid_export_power_w"]], v => v / 1000, "No grid import/export data is available for this period."],
  ["Battery charge / discharge", "Power (kW)", [["Charge", "battery_charge_power_w"], ["Discharge", "battery_discharge_power_w"]], v => v / 1000, "No battery charge/discharge data is available for this period."],
  ["Battery state of charge", "Percent", [["SOC", "battery_soc_percent"]], v => v],
  ["EV state of charge", "Percent", [["Vehicle SOC", "ev_vehicle_soc_percent"]], v => v, "No vehicle SOC data is available for this period."],
  ["Amber prices", "AUD/kWh", [["Buy", "amber_buy_price_aud_per_kwh"], ["Sell", "amber_sell_price_aud_per_kwh"]], v => v],
];

function chartAxisTime(value, includeDate = false) {
  return value ? new Intl.DateTimeFormat(undefined, { ...(includeDate ? { day: "numeric", month: "short" } : {}), hour: "2-digit", minute: "2-digit", timeZone: "Australia/Brisbane" }).format(new Date(value)) : "";
}

function actualReason(reason) {
  return ({future_interval: "Future interval", no_observation: "Awaiting observation", actual_value_missing: "Value unavailable", actual_unhealthy_or_ineligible: "Unhealthy telemetry or excluded baseline", not_scored_or_ineligible: "Awaiting official scoring or excluded baseline", known_charging_without_power: "Excluded: EV charging without charger AC power", known_ev_session_without_ac_power: "Excluded: EV charging without charger AC power", known_ev_session_without_ev_power: "Excluded: EV charging without measured power", ev_active_power_unknown: "Excluded: EV charging power unavailable", invalid_actual_negative_household_demand: "Invalid negative household demand"})[reason] || (reason ? String(reason).replaceAll("_", " ") : "Value unavailable");
}

const householdSeries = [["Issued forecast", "expected"], ["Actual site demand (includes EV)", "site"], ["EV contribution", "ev"], ["Eligible household actual", "actual"]];

function appendHouseholdContext(panel, data) {
  if (data.household_shadow) {
    const s = data.household_shadow;
    const source = {fresh: "Fresh household readings", delayed: "Delayed scores", issued: "Issued forecast fallback"}[s.source];
    const age = s.age_seconds == null ? "" : ` · newest interval ended ${number(s.age_seconds / 60, 1)} minutes before issue`;
    const info = document.createElement("p");
    info.textContent = s.source === "profile" ? `Weather and occupancy forecast · ${s.changed_slots} adjusted intervals · ${s.hourly_count} hourly weather points · Shadow shows the previous household profile${s.fallback?.length ? ' · Limited inputs' : ''}` : `${source} · shadow adjustment ${s.offset_w > 0 ? "+" : ""}${number(s.offset_w, 0)} W${age}${s.eased ? " · eased after a demand drop" : ""}`;
    panel.append(info);
  }
  const count = data.points.filter(p => p.ev_adjustment_w != null).length;
  const note = document.createElement("p"); note.className = "muted";
  note.textContent = `EV power is available for ${count} of ${data.points.length} intervals. The source for each value is shown in the data table. Forecast errors use the eligible household actual.`;
  panel.append(note);
  const heading = document.createElement("h4"); heading.textContent = "Advisory battery actions"; panel.append(heading);
  const actions = data.advisory_actions || [];
  if (!actions.length) {
    const empty = document.createElement("p"); empty.textContent = "No battery recommendation recorded for this forecast."; panel.append(empty); return;
  }
  const list = document.createElement("ul");
  for (const action of actions) {
    const item = document.createElement("li");
    const window = action.selected_start_utc && action.selected_end_utc ? ` · applies ${localTime(action.selected_start_utc)} – ${localTime(action.selected_end_utc)}` : "";
    item.textContent = `${localTime(action.created_at_utc)} · ${action.selected_action || action.status}${window}${action.no_command_issued ? " · No command issued" : ""}`;
    list.append(item);
  }
  panel.append(list);
}

function missingChartValue(point, field) {
  return field === "actual" ? actualReason(point.actual_missing_reason) : "Missing";
}

function makeChart(title, unit, series, points, transform = value => value, emptyMessage = "No chartable data is available for this period.", options = {}) {
  const article = document.createElement("article"); article.className = "panel chart-panel";
  const plottedValue = (point, field) => {
    const available = point.series_available ? point.series_available[field] !== false : point.has_observation;
    return available && isNumeric(point[field]) ? transform(point[field]) : null;
  };
  const chartableSeries = series.map(([name, field], index) => ({ name, field, index })).filter(item => points.some(point => isNumeric(plottedValue(point, item.field))));
  article.innerHTML = `<h3>${safeText(title)}</h3><p class="muted">${safeText(unit)} · gaps are not interpolated</p>`;
  const details = document.createElement("details"); details.className = "table-fallback"; details.innerHTML = `<summary>Accessible data table</summary><div class="table-wrap"><table><thead><tr><th>Time</th>${series.map(([name]) => `<th>${safeText(name)}</th>`).join("")}</tr></thead><tbody>${points.length ? points.map(point => `<tr><td>${localTime(point.timestamp_utc)}</td>${series.map(([, field]) => `<td>${plottedValue(point, field) == null ? safeText(missingChartValue(point, field)) : number(transform(point[field]), 3)}${field === "ev" && point.evNote ? `<br>${safeText(point.evNote)}` : ""}</td>`).join("")}</tr>`).join("") : `<tr><td colspan="${series.length + 1}">No stored rows for this period</td></tr>`}</tbody></table></div>`;
  if (!chartableSeries.length) {
    article.classList.add("chart-panel-empty");
    article.insertAdjacentHTML("beforeend", `<div class="empty-state chart-empty" role="status"><strong>${safeText(emptyMessage)}</strong><span>Historical collection gaps and unavailable normalized flow values are shown as missing.</span></div>`);
    article.append(details);
    return article;
  }
  article.insertAdjacentHTML("beforeend", `<div class="legend">${chartableSeries.map(item => `<span class="series-${item.index}">${safeText(item.name)}</span>`).join("")}</div>`);
  const svg = document.createElementNS(svgNS, "svg"); svg.setAttribute("class", "chart"); svg.setAttribute("viewBox", "0 0 760 250"); svg.setAttribute("role", "img"); svg.setAttribute("aria-label", `${title} chart with missing observations shown as gaps`);
  svg.setAttribute("tabindex", "0");
  const all = chartableSeries.flatMap(item => points.map(point => plottedValue(point, item.field)).filter(isNumeric));
  let min = Math.min(...all), max = Math.max(...all); if (min === max) { min -= 1; max += 1; }
  const timeStart = Date.parse(options.start || points[0].timestamp_utc);
  const timeEnd = Date.parse(options.end || points.at(-1).timestamp_utc);
  const timeSpan = Math.max(timeEnd - timeStart, 1);
  const timeX = time => 35 + (time - timeStart) / timeSpan * 700;
  const x = index => timeX(Date.parse(points[index].timestamp_utc)); const y = value => 220 - ((value - min) / (max - min)) * 190;
  [[35, 20, 35, 220], [35, 220, 735, 220]].forEach(coords => { const line = document.createElementNS(svgNS, "line"); ["x1", "y1", "x2", "y2"].forEach((name, index) => line.setAttribute(name, coords[index])); line.setAttribute("class", "axis"); svg.append(line); });
  if (options.band && points.some(point => isNumeric(plottedValue(point, options.band[0])) && isNumeric(plottedValue(point, options.band[1])))) {
    let bandSegment = [];
    const drawBand = () => {
      if (bandSegment.length > 1) {
        const polygon = document.createElementNS(svgNS, "polygon");
        const upper = bandSegment.map(item => `${item.x},${y(item.upper)}`);
        const lower = [...bandSegment].reverse().map(item => `${item.x},${y(item.lower)}`);
        polygon.setAttribute("points", [...upper, ...lower].join(" "));
        polygon.setAttribute("class", "uncertainty-band"); svg.append(polygon);
      }
      bandSegment = [];
    };
    points.forEach((point, pointIndex) => {
      const lower = plottedValue(point, options.band[0]); const upper = plottedValue(point, options.band[1]);
      if (!isNumeric(lower) || !isNumeric(upper)) { drawBand(); return; }
      bandSegment.push({ x: x(pointIndex), lower, upper });
    }); drawBand();
  }
  chartableSeries.forEach(({ field, index }) => {
    let segment = [];
    const draw = () => {
      if (segment.length > 1) {
        const poly = document.createElementNS(svgNS, "polyline"); poly.setAttribute("points", segment.join(" ")); poly.setAttribute("class", `series-${index}`); svg.append(poly);
      } else if (segment.length === 1) {
        const [cx, cy] = segment[0].split(","); const point = document.createElementNS(svgNS, "circle"); point.setAttribute("cx", cx); point.setAttribute("cy", cy); point.setAttribute("r", "3.5"); point.setAttribute("class", `series-${index}`); svg.append(point);
      }
      segment = [];
    };
    points.forEach((point, pointIndex) => { const value = plottedValue(point, field); if (!isNumeric(value)) { draw(); return; } segment.push(`${x(pointIndex)},${y(value)}`); }); draw();
  });
  if (isNumeric(options.nowPercent)) {
    const marker = document.createElementNS(svgNS, "line"); const markerX = 35 + Math.max(0, Math.min(100, options.nowPercent)) / 100 * 700;
    marker.setAttribute("x1", markerX); marker.setAttribute("x2", markerX); marker.setAttribute("y1", "20"); marker.setAttribute("y2", "220"); marker.setAttribute("class", "now-marker"); svg.append(marker);
  }
  [0, .25, .5, .75, 1].forEach(fraction => {
    const tick = timeStart + fraction * timeSpan;
    const label = document.createElementNS(svgNS, "text"); label.setAttribute("x", timeX(tick)); label.setAttribute("y", "240"); label.setAttribute("text-anchor", fraction === 0 ? "start" : fraction === 1 ? "end" : "middle"); label.setAttribute("class", "chart-axis-label"); label.textContent = chartAxisTime(new Date(tick).toISOString(), timeSpan >= 86400000); svg.append(label);
  });
  const chartWrap = document.createElement("div"); chartWrap.className = "chart-wrap";
  const tooltip = document.createElement("div"); tooltip.className = "chart-tooltip"; tooltip.setAttribute("role", "status");
  chartWrap.append(svg, tooltip); article.append(chartWrap);
  let keyboardIndex = 0;
  const showTooltip = (index, left, top) => {
    keyboardIndex = index;
    const point = points[index];
    tooltip.innerHTML = `<strong>${localTime(point.timestamp_utc)}</strong><br>${chartableSeries.map(({ name, field }) => `${safeText(name)}: ${plottedValue(point, field) == null ? safeText(missingChartValue(point, field)) : `${number(plottedValue(point, field), 3)} ${safeText(unit)}`}`).join("<br>")}${point.evNote ? `<br>EV: ${safeText(point.evNote)}` : ""}${point.actual_missing_reason ? `<br>Actual eligibility: ${safeText(actualReason(point.actual_missing_reason))}` : ""}`;
    tooltip.style.display = "block"; tooltip.style.left = `${left}px`; tooltip.style.top = `${top}px`;
  };
  svg.addEventListener("pointermove", event => {
    const rect = svg.getBoundingClientRect();
    const hoverTime = timeStart + Math.max(0, Math.min(1, ((event.clientX - rect.left) / rect.width * 760 - 35) / 700)) * timeSpan;
    const index = points.reduce((best, point, current) => Math.abs(Date.parse(point.timestamp_utc) - hoverTime) < Math.abs(Date.parse(points[best].timestamp_utc) - hoverTime) ? current : best, 0);
    showTooltip(index, Math.min(event.clientX - rect.left + 12, rect.width - 180), Math.max(event.clientY - rect.top - 20, 0));
  });
  svg.addEventListener("keydown", event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    keyboardIndex = event.key === "Home" ? 0 : event.key === "End" ? points.length - 1 : Math.max(0, Math.min(points.length - 1, keyboardIndex + (event.key === "ArrowLeft" ? -1 : 1)));
    showTooltip(keyboardIndex, Math.min(x(keyboardIndex) + 8, 560), 20);
  });
  svg.addEventListener("pointerleave", () => { tooltip.style.display = "none"; });
  article.append(details);
  return article;
}

function makeEVTimeline(points) {
  const article = document.createElement("article"); article.className = "panel chart-panel";
  article.innerHTML = '<h3>EV connection history</h3><p class="muted">Fresh vehicle-reported charging and plugged states only. Missing states remain unknown.</p>';
  const marked = points.filter(point => point.ev_charging_active === true || point.ev_plugged_in === true);
  if (!marked.length) {
    article.insertAdjacentHTML("beforeend", '<div class="empty-state chart-empty" role="status"><strong>No EV state markers</strong><span>No fresh plugged or charging state is stored for this period.</span></div>');
    return article;
  }
  article.insertAdjacentHTML("beforeend", `<div class="ev-timeline">${marked.map(point => `<span class="ev-marker ${point.ev_charging_active ? "charging" : "plugged"}">${safeText(localTime(point.timestamp_utc))} · ${point.ev_charging_active ? "Charging" : "Plugged idle"}</span>`).join("")}</div>`);
  return article;
}

async function loadHistory() {
  const range = $("#history-range").value; setState("#history-state", "Loading bounded history…"); $("#history-charts").innerHTML = "";
  try {
    const data = await request("history", "timeseries", { range, resolution: "auto" });
    setState("#history-state", `Stored observations from ${localTime(data.effective_start_utc || data.requested_start_utc)} to ${localTime(data.effective_end_utc || data.requested_end_utc)}.`);
    $("#history-summary").innerHTML = `<span>${data.actual_resolution} resolution</span><span>${data.point_count} chart points</span><span>${number(data.coverage_percent, 1)}% coverage</span><span>${data.missing_slot_count} missing five-minute slots</span>`;
    const root = $("#history-charts"); chartDefinitions.forEach(def => {
      const normalizedFlowChart = def[0] === "Grid import / export" || def[0] === "Battery charge / discharge";
      const emptyMessage = normalizedFlowChart && data.normalized_flow_unavailable_due_to_unconfigured_signs ? unconfiguredPowerSignsMessage : def[4];
      root.append(makeChart(def[0], def[1], def[2], data.points, def[3], emptyMessage));
    }); root.append(makeEVTimeline(data.points));
  } catch (error) { if (error.name === "AbortError") return; setState("#history-state", error.message, "error-state"); $("#history-charts").innerHTML = `<div class="panel error-state">${safeText(error.message)}</div>`; }
}

async function loadForecastRuns() {
  setState("#forecast-state", "Loading existing persisted forecast runs…");
  try {
    const data = await request("forecast-runs", "forecast-runs", { limit: 50 }); const select = $("#forecast-run");
    if (data.empty) { select.innerHTML = '<option value="">No persisted runs</option>'; setState("#forecast-state", "No persisted forecast series is available for this period."); $("#forecast-comparison").innerHTML = '<div class="empty-state">The dashboard did not generate a forecast.</div>'; return; }
    const selectedRun = select.value;
    select.innerHTML = data.runs.map(run => `<option value="${run.forecast_run_id}">${safeText(run.forecast_type)} · ${localTime(run.created_at_utc)}</option>`).join("");
    if (data.runs.some(run => String(run.forecast_run_id) === selectedRun)) select.value = selectedRun;
    select.dataset.runs = JSON.stringify(data.runs); await loadForecastComparison();
  } catch (error) { if (error.name === "AbortError") return; setState("#forecast-state", error.message, "error-state"); }
}

async function loadForecastComparison() {
  const id = $("#forecast-run").value; if (!id) return;
  setState("#forecast-state", "Comparing stored forecast points with stored observations (no database write)…");
  try {
    const data = await request("forecast-comparison", "forecast-comparison", { forecast_run_id: id });
    if ($("#forecast-run").value !== id) return;
    if (!data.available) { setState("#forecast-state", data.message); $("#forecast-comparison").innerHTML = `<div class="empty-state">${safeText(data.message)}</div>`; return; }
    setState("#forecast-state", `${data.sample_count} comparable actual samples; ${data.excluded_actual_count || 0} excluded observations; ${data.missing_actual_count - (data.excluded_actual_count || 0)} points without actuals (including future intervals). MAE and bias use comparable samples only; bias is actual minus forecast.`);
    $("#forecast-run-meta").innerHTML = definition([["Created", localTime(data.created_at_utc)], ["Model", data.model_version], ["Horizon", `${localTime(data.horizon_start_utc)} – ${localTime(data.horizon_end_utc)}`], ["MAE", number(data.mae, 3)], ["Bias", number(data.bias, 3)], ["Unit", data.unit]]);
    const points = data.points.map(p => ({ timestamp_utc: p.period_start_utc, series_available: { expected: true, lower: true, upper: true, actual: p.actual_value != null }, actual_missing_reason: p.actual_missing_reason, expected: p.expected_value, actual: p.actual_value, lower: p.lower_value, upper: p.upper_value, site: p.site_actual_w, ev: p.ev_adjustment_w, evNote: [p.ev_source, p.ev_context].filter(Boolean).join(" · ") }));
    const household = ["baseline_household_load", "household_load"].includes(data.forecast_type) && data.unit === "W";
    if (household) points.forEach((point, index) => { point.shadow = data.points[index].household_shadow_w; });
    const series = household ? [...householdSeries, ...(data.household_shadow ? [["Shadow forecast", "shadow"]] : [])] : [["Expected", "expected"], ["Comparable actual", "actual"]];
    const panel = makeChart("Expected versus actual", household ? "kW" : data.unit || "Stored unit", [...series, ["Lower bound", "lower"], ["Upper bound", "upper"]], points, value => household ? value / 1000 : value, undefined, { start: data.horizon_start_utc, end: data.horizon_end_utc });
    if (household) appendHouseholdContext(panel, data);
    if (data.forecast_type === "baseline_household_load") panel.insertAdjacentHTML("beforeend", '<p class="muted">Baseline household demand excludes known EV charging without measured charger AC power and unhealthy or ineligible observations. Those actuals remain gaps; no EV power is inferred or subtracted. Forecast values cover the full selected horizon.</p>');
    const target = $("#forecast-comparison"); target.replaceWith(panel); panel.id = "forecast-comparison";
  } catch (error) { if (error.name === "AbortError") return; if (error.name !== "AbortError" && $("#forecast-run").value === id) setState("#forecast-state", error.message, "error-state"); }
}

function metricCard(label, metric) {
  return `<article class="panel"><p class="eyebrow">${safeText(label)}</p>${definition([
    ["MAE", metric.mae == null ? "Unavailable" : power(metric.mae)],
    ["Bias", metric.bias == null ? "Unavailable" : power(metric.bias)],
    ["RMSE", metric.rmse == null ? "Unavailable" : power(metric.rmse)],
    ["Coverage", `${number(metric.coverage_percent, 1)}%`],
    ["Samples", `${metric.sample_count} / ${metric.total_count}`],
  ])}</article>`;
}

async function loadForecastOperations() {
  setState("#operations-state", "Loading scheduler audit and scored points...");
  try {
    const selectedRun = $("#accuracy-run").value || null;
    const [operations, accuracy, runs] = await Promise.all([
      request("operations-status", "forecast-operations/status"),
      request("forecast-accuracy", "forecast-accuracy", { range: $("#accuracy-range").value, forecast_run_id: selectedRun }),
      request("accuracy-runs", "forecast-runs", { forecast_type: "baseline_household_load", limit: 100 }),
    ]);
    const runSelect = $("#accuracy-run");
    runSelect.innerHTML = `<option value="">All scheduled runs</option>${runs.runs.map(run => `<option value="${run.forecast_run_id}">${localTime(run.created_at_utc)} | ${safeText(run.model_version)}</option>`).join("")}`;
    runSelect.value = selectedRun || "";
    const last = operations.last_attempt;
    const scoring = last?.metadata_json || {};
    $("#operations-status").innerHTML = [
      ["Scoring batch", scoring.scored_point_count ?? "Unavailable", `${scoring.scoring_duration_seconds == null ? "Timing unavailable" : number(scoring.scoring_duration_seconds, 2) + " sec"}; ${scoring.scoring_batch_limit == null ? "batch details unavailable" : scoring.scoring_batch_saturated ? "batch limit reached; backlog may remain" : "bounded batch"}`],
      ["Coordinator", operations.enabled ? operations.scheduler_status : "Disabled", operations.enabled ? "One in-process coordinator" : "Opt-in option is off"],
      ["Last attempt", last ? localTime(last.started_at_utc) : "No attempts", last ? `${last.status} - ${number(last.duration_seconds, 1)} sec` : "Waiting for first aligned boundary"],
      ["Last success", operations.last_successful_run ? localTime(operations.last_successful_run.finished_at_utc) : "None", operations.last_successful_run ? `${operations.last_successful_run.forecast_point_count} points` : "No successful scheduled run"],
      ["Next run", operations.next_scheduled_run_utc ? localTime(operations.next_scheduled_run_utc) : "Not scheduled", "Collector receives a 20-second boundary grace period"],
      ["Reserve", operations.reserve_scheduler_status, "Advisory snapshot only"],
      ["Failure", last?.failure_summary || "None", "Secret-safe bounded summary"],
    ].map(([label, value, detail]) => `<article class="panel"><p class="eyebrow">${safeText(label)}</p><div class="quality-metric">${safeText(value)}</div><p class="muted">${safeText(detail)}</p></article>`).join("");
    if (!accuracy.available) {
      setState("#operations-state", `${operations.enabled ? "Scheduler enabled." : "Scheduler disabled."} ${accuracy.message}`);
      $("#accuracy-summary").innerHTML = "";
      $("#accuracy-content").innerHTML = `<div class="panel empty-state">${safeText(accuracy.message)}</div>`;
      return;
    }
    setState("#operations-state", "Completed points are scored after the configured delay; missing and unhealthy actuals are excluded from errors.");
    $("#accuracy-summary").innerHTML = `<span>MAE ${power(accuracy.metrics.mae)}</span><span>Bias ${power(accuracy.metrics.bias)}</span><span>RMSE ${power(accuracy.metrics.rmse)}</span><span>Coverage ${number(accuracy.metrics.coverage_percent, 1)}%</span>`;
    const points = accuracy.points.map(point => ({ timestamp_utc: point.period_start_utc, series_available: { expected: true, actual: point.health_eligible === true }, actual_missing_reason: point.missing_reason, expected: point.expected_value, actual: point.actual_value }));
    const chart = selectedRun ? makeChart("Scheduled expected versus eligible actual", "kW", [["Expected", "expected"], ["Actual", "actual"]], points, value => value / 1000, "Scored points are not yet available for this range.") : null;
    const groups = [
      ["Horizon", accuracy.by_horizon], ["Local hour", accuracy.by_local_hour],
      ["Day type", accuracy.by_day_type], ["Model", accuracy.by_model_version],
      ["Forecast type", accuracy.by_forecast_type],
    ].flatMap(([title, values]) => Object.entries(values).map(([label, metric]) => metricCard(`${title}: ${label}`, metric)));
    const target = $("#accuracy-content"); target.innerHTML = "";
    const limitReached = accuracy.points.length >= 2500;
    target.insertAdjacentHTML("beforeend", `<p class="${limitReached ? "schema-notice" : "muted"}">${limitReached ? "The 2,500-point query limit was reached. Metrics describe only the returned earliest points and may not cover the full selected range. Select a single run or a shorter range. " : ""}Returned forecast points: ${accuracy.points.length}. Metrics describe these points, including overlapping versions; coverage measures eligible actuals within this returned set.</p>`);
    if (chart) target.append(chart);
    else target.insertAdjacentHTML("beforeend", '<p class="muted">Metrics include overlapping forecast versions. Select one forecast run to view its time series; versions are not joined into a single curve.</p>');
    target.insertAdjacentHTML("beforeend", groups.join(""));
  } catch (error) { if (error.name === "AbortError") return; setState("#operations-state", error.message, "error-state"); }
}

async function loadReserveHistory() {
  const target = $("#reserve-history");
  try {
    const data = await request("reserve-history", "reserve-history", { range: "30d" });
    if (!data.available) { target.innerHTML = `<div class="empty-state">${safeText(data.message)}</div>`; return; }
    target.innerHTML = `<div class="table-wrap"><table><thead><tr><th>Evaluation</th><th>Recommended</th><th>Gross</th><th>Battery</th><th>Demand</th><th>Uncertainty</th><th>Tradable</th><th>Confidence</th><th>Ready</th></tr></thead><tbody>${data.runs.map(run => `<tr><td>${localTime(run.evaluation_timestamp_utc)}</td><td>${energy(run.recommended_reserve_kwh)}</td><td>${energy(run.gross_reserve_requirement_kwh)}</td><td>${energy(run.battery_energy_kwh)}</td><td>${energy(run.expected_demand_kwh)}</td><td>${energy(run.uncertainty_buffer_kwh)}</td><td>${energy(run.potentially_tradable_kwh)}</td><td>${safeText(run.confidence)}</td><td>${run.readiness ? "Yes" : "No"}</td></tr>`).join("")}</tbody></table></div><p class="advisory">Advisory only. Every stored run records command_issued = false.</p>`;
  } catch (error) { if (error.name === "AbortError") return; target.innerHTML = `<div class="error-state">${safeText(error.message)}</div>`; }
}

async function loadQuality() {
  setState("#quality-state", "Loading bounded collection and health summary…");
  try {
    const [data, storage] = await Promise.all([request("quality", "data-quality", { range: "30d" }), request("storage", "forecast-storage")]); setState("#quality-state", `Quality from ${localTime(data.range_start_utc)} to ${localTime(data.range_end_utc)}.`);
    const cards = [
      ["Coverage", `${number(data.coverage_percent, 1)}%`, `${data.collected_slots} of ${data.expected_five_minute_slots} slots`],
      ["Missing slots", data.missing_slots, `Longest gap ${data.longest_gap_minutes} min`],
      ["Current collection", data.current_collection_healthy ? "Healthy" : "Needs attention", `Recent 24h coverage ${number(data.current_24h_coverage_percent, 1)}%; historic window missing ${data.historic_missing_slots}`],
      ["Complete days", data.complete_calendar_days, `${data.complete_overnight_periods} complete overnights`],
      ["Baseline training", data.eligible_baseline_rows, `${Object.values(data.ineligible_baseline_rows_by_reason).reduce((a,b) => a+b,0)} ineligible rows`],
      ["EV telemetry", data.ev_integration_configured ? data.ev_telemetry_fresh ? "Fresh" : "Needs attention" : "Disabled", data.ev_telemetry_available ? "Vehicle telemetry available" : "Vehicle telemetry unavailable"],
      ["Charger AC power", data.independent_ac_charger_power_available ? "Available" : "No", `${data.known_charging_rows_excluded} known charging rows excluded`],
      ["Power signs", `${data.configured_grid_power_sign} / ${data.configured_battery_power_sign}`, `${data.configured_sign_confidence} confidence; ${data.configured_sign_supporting_samples} samples; ${number(data.configured_balance_tolerance_w, 1)} W tolerance`],
      ["Balance residual", `P95 ${power(data.residual_p95_w)}`, `Median ${power(data.residual_median_w)}; max ${power(data.residual_max_w)}; ${data.rows_above_tolerance} above tolerance`],
      ["Observation weather context", data.weather_measurements_present ? "Present" : "Unavailable", "This describes collector observations, not the separately collected forecasts in Weather archive. Temperature adjustment is unavailable."],
      ["Forecast storage", `${storage.tables.reduce((sum, item) => sum + item.row_count, 0)} rows`, `${storage.retention_health}; detail ${storage.point_retention_days}d, runs ${storage.run_retention_days}d`],
      ["Training history", `${percent(data.verified_share * 100)} EV-verified`, `${percent(data.unverified_share * 100)} unverified; policy ${data.training_policy}`],
      ["Tier 1 readiness", `${data.exact_slots_currently_qualified} / ${data.exact_slots_total}`, `${number(data.exact_slot_coverage_percent, 2)}% exact weekday/five-minute buckets qualified`],
    ];
    const domains = Object.entries(data.domain_health).map(([name, value]) => `<article class="panel"><h3>${safeText(name[0].toUpperCase()+name.slice(1))}</h3>${definition([["Healthy", value.healthy_count], ["Unhealthy", value.unhealthy_count], ["Average score", percent(value.average_score)], ["Warnings", value.warning_count], ["Errors", value.error_count]])}<ul class="issue-list">${value.most_common_issues.slice(0,3).map(issue => `<li>${safeText(issue.code)} · ${safeText(issue.entity_id || "domain")} · ${issue.count}</li>`).join("") || "<li>No persisted issues</li>"}</ul></article>`).join("");
    const evWarning = data.ev_contamination_warning ? '<aside class="panel schema-notice" role="note"><strong>EV contamination warning</strong><p>Confirmed fresh charging rows are excluded, but EV energy separation is incomplete until independent charger AC power is measured and validated.</p></aside>' : "";
    const incidents = data.incidents || {};
    const incidentDetails = `<article class="panel"><h3>Collection gaps and telemetry incidents</h3><p>${incidents.collection_gap_period_count || 0} collection gaps; ${incidents.telemetry_incident_count || 0} telemetry incidents. ${incidents.incident_details_truncated ? "Showing the latest 20 of each type." : ""}</p><ul>${(incidents.collection_gap_periods || []).map(item => `<li>Absent collection: ${localTime(item.start_utc)} to ${localTime(item.end_utc)}; ${item.slots * 5} min</li>`).join("")}${(incidents.telemetry_incidents || []).map(item => `<li>Stored unhealthy telemetry: ${localTime(item.start_utc)} to ${localTime(item.end_utc)}; ${item.slots * 5} min; ${safeText(item.reasons.join(", "))}; ${safeText(item.entities.join(", "))}; recovery ${localTime(item.recovered_at_utc)}</li>`).join("")}</ul><p>Training exclusions are reported separately above. Missing values are retained.</p></article>`;
    $("#quality-content").innerHTML = `<div class="quality-grid">${cards.map(([label,value,detail]) => `<article class="panel"><p class="eyebrow">${safeText(label)}</p><div class="quality-metric">${safeText(value)}</div><p class="muted">${safeText(detail)}</p></article>`).join("")}${evWarning}</div><h3>Domain health</h3><div class="quality-grid">${domains}</div>${incidentDetails}`;
  } catch (error) { if (error.name === "AbortError") return; setState("#quality-state", error.message, "error-state"); }
}

async function loadCalibration() {
  setState("#calibration-state", "Loading aligned scheduled-run calibration...");
  try {
    const data = await request("calibration", "forecast-calibration", { range: "30d" });
    const metric = data.metrics;
    setState("#calibration-state", data.status_reason);
    const baseline = data.baseline_reference;
    const legacy = data.legacy_baseline_metrics;
    const identity = data.current_identity;
    const cards = [
      ["Current model status", data.status, `${data.complete_date_count} complete independent local date(s); ${data.complete_weekday_count} weekday and ${data.complete_weekend_count} weekend`],
      ["Raw rolling predictions", number(data.raw_prediction_row_count, 0), `${number(data.eligible_score_row_count, 0)} eligible score row(s); overlaps retained as operational volume`],
      ["Unique actual targets", number(data.unique_actual_target_slot_count, 0), `${number(data.eligible_actual_target_slot_count, 0)} eligible target slot(s); ${number(data.independent_target_horizon_slot_count, 0)} target/horizon cell(s)`],
      ["Durable rollup coverage", percent(data.rollup_completeness_percent), `${number(data.calculated_rollup_row_count, 0)} of ${number(data.expected_rollup_row_count, 0)} expected date/horizon rollup(s); ${data.truncated ? "explicitly truncated" : "not truncated"}`],
      ["Current model bias", power(metric.bias_w), "Positive means forecast above actual"],
      ["Current model MAE", power(metric.mae_w), `RMSE ${power(metric.rmse_w)}; WAPE ${percent(metric.wape_percent)}`],
      ["Current model coverage", percent(metric.coverage), `${metric.eligible_points} of ${metric.total_points} points`],
      ["Cumulative underforecast", energy(data.cumulative_underforecast_kwh), `P90 ${energy(data.p90_cumulative_underforecast_kwh)}; P95 ${energy(data.p95_cumulative_underforecast_kwh)}`],
      ["Pre-v0.5.1 / legacy baseline", legacy.eligible_points ? `Bias ${power(legacy.bias_w)}` : `Bias ${power(baseline.bias_w)}`, legacy.eligible_points ? `MAE ${power(legacy.mae_w)} from ${data.legacy_baseline_run_count} legacy run(s)` : `Measured reference MAE ${power(baseline.mae_w)}; 46.9 kWh forecast vs 27.8 kWh actual`],
      ["Current cohort", identity.alignment_version, `Policy ${identity.training_policy}; model ${identity.model_version}`],
    ];
    const horizons = Object.entries(data.metrics_by_horizon).map(([name, value]) => `<article class="panel"><h3>${safeText(name)}</h3>${definition([["Bias", power(value.bias_w)], ["MAE", power(value.mae_w)], ["RMSE", power(value.rmse_w)], ["Coverage", percent(value.coverage)]])}</article>`).join("");
    $("#calibration-content").innerHTML = `${cards.map(([label, value, detail]) => `<article class="panel"><p class="eyebrow">${safeText(label)}</p><div class="quality-metric">${safeText(value)}</div><p class="muted">${safeText(detail)}</p></article>`).join("")}${horizons}`;
  } catch (error) { if (error.name === "AbortError") return; setState("#calibration-state", error.message, "error-state"); }
}

async function loadSolarDiagnostics() {
  setState("#solar-state", "Loading daily Solcast and realised-PV evidence...");
  try {
    const data = await request("solar", "solar-forecast-diagnostics", { range: "30d" });
    setState("#solar-state", data.truncated ? "The bounded result was explicitly truncated." : "Daily diagnostics loaded; no automatic derating is applied.");
    $("#solar-content").innerHTML = data.days.map(day => `<article class="panel"><h3>${safeText(day.local_date)}</h3>${definition([["Evidence label", day.classification], ["Comparison", ({complete_day:"Completed day with sufficient coverage",incomplete_day:"Day still in progress",insufficient_coverage_or_forecast:"Insufficient daily coverage or forecast"})[day.comparison_status] || "Unavailable"], ["First stored forecast snapshot", localTime(day.forecast_snapshot_observed_at)], ["Coverage", percent(day.coverage_percent)], [day.day_complete ? "Recorded PV energy" : "Generation so far", energy(day.actual_pv_kwh)], ["Full-day Solcast P10 / P50 / P90", `${energy(day.solcast_p10_kwh)} / ${energy(day.solcast_p50_kwh)} / ${energy(day.solcast_p90_kwh)}`], ["Actual minus P50", energy(day.actual_minus_p50_kwh)], ["Actual minus P50 (% of actual)", percent(day.signed_percentage_error_percent)], ["Inside Solcast range", day.actual_in_solcast_range == null ? "Unavailable" : (day.actual_in_solcast_range ? "Yes" : "No")], ["Minimum battery headroom", percent(day.minimum_battery_headroom_percent)], ["Battery charge / discharge", `${number(day.battery_charge_minutes, 0)} / ${number(day.battery_discharge_minutes, 0)} min`], ["Near-full battery", `${number(day.near_full_battery_minutes, 0)} min`], ["Possible clipping context", `${number(day.possible_inverter_clipping_minutes, 0)} min`], ["Export context", `${number(day.export_minutes, 0)} min`], ["Observed work modes", (day.observed_work_modes || []).join(", ") || "Unavailable"]])}<p class="muted">${safeText(day.interpretation)} The snapshot is the first forecast stored that day; its original issue time is unverified.</p></article>`).join("") || '<article class="panel"><p>No sufficiently bounded daily data is available.</p></article>';
  } catch (error) { if (error.name === "AbortError") return; setState("#solar-state", error.message, "error-state"); }
}

async function loadArbitrage() {
  setState("#arbitrage-state", "Loading immutable capture and advice…");
  try {
    const data = await request("arbitrage", "arbitrage");
    setState("#arbitrage-state", `${data.status} · execution ${data.execution}`);
    $("#arbitrage-content").innerHTML = data.items.map(item => {
      const e = item.expected_candidate_value;
      const p = item.provenance || {};
      const pairs = e?.comparisons || {};
      const paths = e?.paths || {};
      const reserve = item.reserve_summary || {};
      const semantics = item.input_semantics || {};
      const binding = semantics.reserve_binding || {};
      const priceInput = semantics.prices?.import_price || {};
      const inputValues = [["Price interpretation", semantics.price_mode || "Legacy strict/raw"],
        ["Price source basis", priceInput.basis || "Original captured intervals"],
        ["Import full-series raw / interpreted seconds", priceInput.periods ? `${priceInput.raw_duration_seconds} / ${priceInput.interpreted_duration_seconds}` : "Unavailable"],
        ["Reserve binding", binding.mode || "Legacy fixed research floor"],
        ["Linked reserve field / hash", binding.source_field ? `${binding.source_field} / ${binding.snapshot_sha256}` : "Not linked"],
        ["Capacity-floor constraint", semantics.full_capacity_floor ? "Floor equals capacity: no permitted model discharge; R/P identity is scenario-specific" : "See resolved floor and modelled margins"]];
      const values = [...inputValues, ["Reserve floor / branch energy", `${energy(reserve.floor_stored_kwh)} / ${energy(reserve.branch_stored_kwh)}`], ["Conditional capacity", energy(reserve.capacity_stored_kwh)], ["Reserve scope", reserve.scope], ["Minimum R / P / G reserve margins", `${energy(paths.R?.minimum_policy_margin_kwh)} / ${energy(paths.P?.minimum_policy_margin_kwh)} / ${energy(paths.G?.minimum_policy_margin_kwh)}`], ["Terminal R / P / G energy", `${energy(paths.R?.terminal_energy_kwh)} / ${energy(paths.P?.terminal_energy_kwh)} / ${energy(paths.G?.terminal_energy_kwh)}`], ["Charging clipping reasons", (item.action_clipping_reasons?.G || []).join(", ") || (e ? "None in modelled action window" : "Unavailable")], ["Status", item.status], ["Research selection", item.selected], ["Created", localTime(item.created_at)], ["Expires", localTime(item.expires_at)], ["Profile", item.profile_id], ["Model", p.model], ["Forecast / reserve IDs", `${p.forecast_id ?? "Unavailable"} / ${p.reserve_id ?? "Unavailable"}`], ["Commit witness", localTime(p.commit_witness)], ["Provider issue time", p.provider_issue], ["Physical applicability", p.physical_applicability], ["Total-load basis", item.research_load_basis || item.load_basis], ["Expected R / P / G cost", e ? `${money(e.costs_aud.R)} / ${money(e.costs_aud.P)} / ${money(e.costs_aud.G)}` : "Unavailable"], ["Preservation benefit", money(pairs.preservation?.primary_comparative_gross_value_aud)], ["Additional charging benefit", money(pairs.charging_increment?.primary_comparative_gross_value_aud)], ["Combined benefit before wear", money(pairs.combined?.primary_comparative_gross_value_aud)], ["Requested / delivered charging", `${energy(paths.G?.requested_action_ac_kwh)} / ${energy(paths.G?.delivered_action_ac_kwh)}`], ["Observed accounting", item.observed_accounting == null ? "Unavailable here; actual operation remains separate" : money(item.observed_accounting)], ["Later simulated comparison", item.simulated_comparative_value == null ? "Awaiting admitted outcome" : money(item.simulated_comparative_value)], ["Export", "Experimental offline model only; physical export locked"], ["Wear / uncertainty", "Not included in frozen gross value; use declared sensitivity scenarios"]];
      const sourceRows = Object.entries(item.sources || {}).filter(([key]) => key.endsWith("forecast")).map(([key, source]) => `<article class="panel"><h3>${safeText(key.replaceAll("_", " "))}</h3><p class="muted">HA cached per_kwh (${safeText(source?.attributes?.unit_of_measurement)}) · first 288 intervals; source report age ${age(item.source_ages_seconds?.[key])}; provider issue unknown.</p><details><summary>Captured interval table (bounded to 288 rows)</summary><div class="table-wrap" tabindex="0" role="region" aria-label="Captured forecast intervals"><table><thead><tr><th>Interval start</th><th>Interval end</th><th>Price (reported domain)</th></tr></thead><tbody>${(source?.forecasts || []).slice(0, 288).map(row => `<tr><td>${safeText(localTime(row.start_time))}</td><td>${safeText(localTime(row.end_time))}</td><td>${safeText(price(row.per_kwh))}</td></tr>`).join("")}</tbody></table></div></details></article>`).join("");
      return `<article class="panel overview-wide"><h3>Current opportunity evidence</h3>${definition(values)}<ul class="issue-list">${(item.reasons || []).map(r => `<li>${safeText(r)}</li>`).join("") || "<li>No research admission errors; execution prerequisites still unverified</li>"}</ul><p class="muted">Capture hash: <span class="capture-hash">${safeText(p.capture_hash)}</span>. Missing values remain unavailable; overlapping comparisons must not be aggregated as household benefit.</p></article>${sourceRows}`;
    }).join("") || `<article class="panel"><h3>Awaiting approved capture deployment</h3><p>No arbitrage receipt has been persisted. Existing Forecast vs Actual and shadow accounting remain available.</p></article>`;
    data.items.forEach(item => {
      Object.entries(item.sources || {}).filter(([key]) => key.endsWith("forecast")).forEach(([key, source]) => {
        const points = [];
        (source?.forecasts || []).slice(0, 288).forEach(row => {
          if (points.length && Date.parse(points.at(-1).timestamp_utc) < Date.parse(row.start_time)) {
            points.push({timestamp_utc: points.at(-1).timestamp_utc, quote: null, series_available: {quote: false}});
          }
          points.push({timestamp_utc: row.start_time, quote: row.per_kwh, series_available: {quote: true}});
          points.push({timestamp_utc: row.end_time, quote: row.per_kwh, series_available: {quote: true}});
        });
        if (points.length) $("#arbitrage-content").append(makeChart(`${key.replaceAll("_", " ")} — captured interval quotes`, source?.attributes?.unit_of_measurement || "unknown price domain", [["Cached per_kwh", "quote"]], points));
      });
    });
  } catch (error) { if (error.name === "AbortError") return; setState("#arbitrage-state", error.message, "error-state"); }
}

function activateTab() {
  const name = location.hash.slice(1) || "overview"; const valid = $$(".page").some(page => page.id === name) ? name : "overview";
  $$(".page").forEach(page => page.hidden = page.id !== valid); $$(".tabs a").forEach(link => link.setAttribute("aria-current", link.dataset.tab === valid ? "page" : "false"));
  if (valid === "arbitrage" && !state.loaded.has("arbitrage")) { state.loaded.add("arbitrage"); loadArbitrage(); }
  if (valid === "history" && !state.loaded.has("history")) { state.loaded.add("history"); loadHistory(); }
  if (valid === "forecasts" && !state.loaded.has("forecasts")) { state.loaded.add("forecasts"); loadForecastRuns(); }
  if (valid === "forecast-operations" && !state.loaded.has("operations")) { state.loaded.add("operations"); loadForecastOperations(); }
  if (valid === "calibration" && !state.loaded.has("calibration")) { state.loaded.add("calibration"); loadCalibration(); }
  if (valid === "solar-diagnostics" && !state.loaded.has("solar")) { state.loaded.add("solar"); loadSolarDiagnostics(); }
  if (valid === "reserve" && !state.loaded.has("reserve")) { state.loaded.add("reserve"); loadReserve(); loadReserveHistory(); }
  if (valid === "decisions" && !state.loaded.has("decisions")) { state.loaded.add("decisions"); loadDecisions(); }
  if (valid === "data-quality" && !state.loaded.has("quality")) { state.loaded.add("quality"); loadQuality(); }
}

function schedule(key, callback, milliseconds) { clearInterval(state.timers.get(key)); state.timers.set(key, setInterval(() => { if (!document.hidden) callback(); }, milliseconds)); }
document.addEventListener("visibilitychange", () => { if (document.hidden) state.controllers.forEach(controller => controller.abort()); else { loadStatus(); loadLive(); refreshAnalytics(); } });
window.addEventListener("hashchange", activateTab);
$("#history-range").addEventListener("change", loadHistory);
$("#forecast-run").addEventListener("change", loadForecastComparison);
$("#accuracy-range").addEventListener("change", loadForecastOperations);
$("#accuracy-run").addEventListener("change", loadForecastOperations);
try {
  const storedForecastCardMode = localStorage.getItem("forecast-card-mode");
  if (["live", "latest_complete"].includes(storedForecastCardMode)) $("#forecast-card-mode").value = storedForecastCardMode;
} catch { /* Storage can be blocked in an embedded dashboard. */ }
$("#forecast-card-mode").addEventListener("change", () => {
  try { localStorage.setItem("forecast-card-mode", $("#forecast-card-mode").value); }
  catch { /* Keep the selection usable for this session. */ }
  loadForecastActualCard();
});

loadStatus(); loadLive(); loadShadowOverview(); loadForecastActualCard(); loadReserve(); loadReserveHistory(); state.loaded.add("reserve"); activateTab();
schedule("status", loadStatus, 30000); schedule("live", loadLive, 30000);
function refreshAnalytics() { if (!document.hidden) { loadShadowOverview(); loadForecastActualCard(); if (state.loaded.has("history")) loadHistory(); if (state.loaded.has("forecasts")) loadForecastRuns(); if (state.loaded.has("operations")) loadForecastOperations(); if (state.loaded.has("calibration")) loadCalibration(); if (state.loaded.has("solar")) loadSolarDiagnostics(); if (state.loaded.has("reserve")) { loadReserve(); loadReserveHistory(); } if (state.loaded.has("decisions")) loadDecisions(); if (state.loaded.has("quality")) loadQuality(); if (state.loaded.has("arbitrage")) loadArbitrage(); } }
schedule("slow", refreshAnalytics, 300000);

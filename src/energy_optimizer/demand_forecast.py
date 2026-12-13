"""Explainable hierarchical household-demand forecasting."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, time, timedelta
from statistics import median
from typing import Any, Literal

from pydantic import BaseModel, Field

from energy_optimizer.data_validation import materially_negative_household_demand
from energy_optimizer.timestamps import aware_datetime
from energy_optimizer.training_provenance import (
    TrainingCohort,
    TrainingPolicy,
    classify_training_cohort,
    summarize_training_provenance,
)

FallbackMode = Literal["banded", "flat"]
ForecastTier = Literal[
    "tier1_exact",
    "tier2_day_type_30m",
    "tier3_all_days_30m",
    "tier4_recent_band",
    "tier5_fallback",
]
DemandConfidenceRating = Literal["low", "medium_low", "medium", "high"]
FALLBACK_BANDS = ("overnight", "morning", "daytime", "evening", "late_evening")
TIERS: tuple[ForecastTier, ...] = (
    "tier1_exact",
    "tier2_day_type_30m",
    "tier3_all_days_30m",
    "tier4_recent_band",
    "tier5_fallback",
)


class FallbackContribution(BaseModel):
    configured_power_kw: float = Field(ge=0)
    slot_count: int = Field(ge=0)
    energy_kwh: float = Field(ge=0)


class TierContribution(BaseModel):
    slot_count: int = Field(ge=0)
    sample_count: int = Field(ge=0)
    energy_kwh: float = Field(ge=0)
    average_variability: float | None = Field(default=None, ge=0)
    average_sample_age_days: float | None = Field(default=None, ge=0)
    description: str


class ForecastSlotDecision(BaseModel):
    period_start_local: datetime
    period_end_local: datetime
    duration_minutes: float = Field(gt=0)
    tier: ForecastTier
    estimated_power_kw: float = Field(ge=0)
    expected_energy_kwh: float = Field(ge=0)
    sample_count: int = Field(ge=0)
    variability: float | None = Field(default=None, ge=0)
    explanation: str


class DemandDiagnostics(BaseModel):
    total_observations_examined: int = Field(ge=0)
    eligible_baseline_observations: int = Field(ge=0)
    ineligible_observations_by_reason: dict[str, int]
    minimum_samples_per_weekday_slot: int = Field(gt=0)
    historical_slots_qualified: int = Field(ge=0)
    slots_with_insufficient_matching_history: int = Field(ge=0)
    slots_with_no_matching_history: int = Field(ge=0)
    matching_rule: str
    legacy_row_policy: str
    samples_available_by_tier: dict[str, int]
    tier_contributions: dict[str, TierContribution]
    fallback_share: float | None = Field(default=None, ge=0, le=1)
    eligible_history_days: int = Field(ge=0)
    history_duration_days: float = Field(ge=0)
    complete_overnight_periods: int = Field(ge=0)
    complete_daily_periods: int = Field(ge=0)
    exact_history_share: float | None = Field(default=None, ge=0, le=1)
    grouped_history_share: float | None = Field(default=None, ge=0, le=1)
    recent_band_share: float | None = Field(default=None, ge=0, le=1)
    configured_fallback_share: float | None = Field(default=None, ge=0, le=1)
    weak_estimate_share: float | None = Field(default=None, ge=0, le=1)
    independent_ev_telemetry_available: bool
    ev_contamination_risk: str | None
    known_ev_session_rows_excluded: int = Field(ge=0)
    direct_ev_power_rows_retained: int = Field(ge=0)
    unidentified_ev_contamination_risk: bool
    same_partial_day_samples_excluded: int = Field(ge=0)
    future_samples_excluded: int = Field(ge=0)
    prior_forecast_mape: float | None = Field(default=None, ge=0)
    training_policy: TrainingPolicy = "legacy_all_eligible"
    training_sample_count: int = Field(default=0, ge=0)
    training_cohort_counts: dict[str, int] = Field(default_factory=dict)
    verified_share: float = Field(default=0, ge=0, le=1)
    unverified_share: float = Field(default=0, ge=0, le=1)
    first_verified_ev_telemetry_utc: datetime | None = None
    verified_history_start_utc: datetime | None = None
    contamination_reason: str | None = None
    exact_slots_total: int = Field(default=2016, gt=0)
    exact_slot_coverage_percent: float = Field(default=0, ge=0, le=100)
    exact_slots_currently_qualified: int = Field(default=0, ge=0, le=2016)


class DemandForecast(BaseModel):
    start_local: datetime
    end_local: datetime
    expected_energy_kwh: float = Field(ge=0)
    history_sample_count: int = Field(ge=0)
    historical_slot_count: int = Field(ge=0)
    fallback_slot_count: int = Field(ge=0)
    fallback_mode: FallbackMode
    fallback_contributions: dict[str, FallbackContribution]
    slot_decisions: list[ForecastSlotDecision]
    partial_slot_count: int = Field(ge=0)
    diagnostics: DemandDiagnostics
    recent_adjustment: float = Field(gt=0)
    confidence: DemandConfidenceRating
    confidence_score: int = Field(ge=0, le=100)
    confidence_ceilings: list[str]
    explanation: str


def forecast_household_demand(
    rows: list[Any],
    *,
    start_local: datetime,
    end_local: datetime,
    minimum_samples: int,
    fallback_kw: float,
    fallback_mode: FallbackMode = "flat",
    fallback_band_powers_kw: dict[str, float] | None = None,
    recent_days: int = 7,
    tier2_minimum_samples: int = 3,
    tier3_minimum_samples: int = 3,
    tier4_minimum_samples: int = 6,
    tier4_lookback_days: int = 7,
    weekend_days: set[int] | None = None,
    complete_period_fraction: float = 0.90,
    low_ceiling_complete_days: int = 2,
    medium_low_ceiling_complete_days: int = 7,
    weak_tier_share_ceiling: float = 0.50,
    prior_forecast_mape: float | None = None,
    training_policy: TrainingPolicy = "legacy_all_eligible",
    scheduled_w: dict[datetime, float] | None = None,
) -> DemandForecast:
    """Forecast each five-minute slot using the strongest available tier."""
    if start_local.tzinfo is None or end_local.tzinfo is None:
        raise ValueError("demand forecast datetimes must be timezone-aware")
    if end_local < start_local:
        raise ValueError("demand forecast end must not precede start")
    weekends = weekend_days or {5, 6}
    band_powers = _fallback_powers(
        mode=fallback_mode, flat_kw=fallback_kw, configured=fallback_band_powers_kw
    )
    samples, ineligible, same_day_excluded, future_excluded = _eligible_samples(
        rows, start_local
    )
    exact: dict[tuple[int, int], list[_Sample]] = defaultdict(list)
    day_type: dict[tuple[bool, int], list[_Sample]] = defaultdict(list)
    all_days: dict[int, list[_Sample]] = defaultdict(list)
    recent_band: dict[str, list[_Sample]] = defaultdict(list)
    recent_cutoff = start_local - timedelta(days=tier4_lookback_days)
    for sample in samples:
        slot = sample.local.hour * 12 + sample.local.minute // 5
        bucket = sample.local.hour * 2 + sample.local.minute // 30
        exact[(sample.local.weekday(), slot)].append(sample)
        day_type[(sample.local.weekday() in weekends, bucket)].append(sample)
        all_days[bucket].append(sample)
        if sample.local >= recent_cutoff:
            recent_band[_band_for_time(sample.local.time())].append(sample)

    start_utc = start_local.astimezone(UTC)
    end_utc = end_local.astimezone(UTC)
    current_utc = _floor_five_minutes(start_local).astimezone(UTC)
    decisions: list[ForecastSlotDecision] = []
    tier_energy: Counter[str] = Counter()
    tier_slots: Counter[str] = Counter()
    tier_samples: Counter[str] = Counter()
    tier_variability: dict[str, list[float]] = defaultdict(list)
    tier_sample_age: dict[str, list[float]] = defaultdict(list)
    fallback_energy: Counter[str] = Counter()
    fallback_slots: Counter[str] = Counter()
    insufficient_exact = 0
    no_exact = 0
    total_energy = 0.0
    selected_samples: list[_Sample] = []
    while current_utc < end_utc:
        local = current_utc.astimezone(start_local.tzinfo)
        segment_start = max(current_utc, start_utc)
        segment_end = min(current_utc + timedelta(minutes=5), end_utc)
        if segment_end <= segment_start:
            current_utc += timedelta(minutes=5)
            continue
        slot = local.hour * 12 + local.minute // 5
        bucket = local.hour * 2 + local.minute // 30
        band = _band_for_time(local.time())
        exact_values = exact[(local.weekday(), slot)]
        if exact_values and len(exact_values) < minimum_samples:
            insufficient_exact += 1
        elif not exact_values:
            no_exact += 1
        tier, selected, description = _select_tier(
            exact_values=exact_values,
            day_type_values=day_type[(local.weekday() in weekends, bucket)],
            all_day_values=all_days[bucket],
            recent_band_values=recent_band[band],
            tier1_minimum=minimum_samples,
            tier2_minimum=tier2_minimum_samples,
            tier3_minimum=tier3_minimum_samples,
            tier4_minimum=tier4_minimum_samples,
            training_policy=training_policy,
        )
        selected_samples.extend(selected)
        if tier == "tier5_fallback":
            power = band_powers[band]
            variability = None
            sample_count = 0
            fallback_slots[band] += 1
        else:
            values = [item.power_kw for item in selected]
            power = (
                median(values)
                if tier == "tier4_recent_band"
                else sum(values) / len(values)
            )
            variability = _variability(values)
            sample_count = len(values)
            if variability is not None:
                tier_variability[tier].append(variability)
            tier_sample_age[tier].extend(
                max((local - item.local).total_seconds() / 86400, 0.0)
                for item in selected
            )
        if scheduled_w and current_utc in scheduled_w:
            power = scheduled_w[current_utc] / 1000
            description = "Scheduled weather and occupancy forecast. " + description
        hours = max((segment_end - segment_start).total_seconds() / 3600, 0.0)
        energy = power * hours
        total_energy += energy
        tier_energy[tier] += energy
        tier_slots[tier] += 1
        tier_samples[tier] += sample_count
        if tier == "tier5_fallback":
            fallback_energy[band] += energy
        decisions.append(
            ForecastSlotDecision(
                period_start_local=segment_start.astimezone(start_local.tzinfo),
                period_end_local=segment_end.astimezone(start_local.tzinfo),
                duration_minutes=round(hours * 60, 6),
                tier=tier,
                estimated_power_kw=round(power, 3),
                expected_energy_kwh=round(energy, 6),
                sample_count=sample_count,
                variability=None if variability is None else round(variability, 3),
                explanation=description,
            )
        )
        current_utc += timedelta(minutes=5)

    total_slots = len(decisions)
    fallback_count = tier_slots["tier5_fallback"]
    fallback_share = fallback_count / total_slots if total_slots else 0.0
    contributions = {
        tier: TierContribution(
            slot_count=tier_slots[tier],
            sample_count=tier_samples[tier],
            energy_kwh=round(tier_energy[tier], 3),
            average_variability=(
                round(sum(tier_variability[tier]) / len(tier_variability[tier]), 3)
                if tier_variability[tier]
                else None
            ),
            average_sample_age_days=(
                round(sum(tier_sample_age[tier]) / len(tier_sample_age[tier]), 2)
                if tier_sample_age[tier]
                else None
            ),
            description=_tier_description(tier),
        )
        for tier in TIERS
    }
    completeness = _history_completeness(samples, complete_period_fraction)
    exact_share = tier_slots["tier1_exact"] / total_slots if total_slots else 0.0
    grouped_share = (
        tier_slots["tier2_day_type_30m"] / total_slots if total_slots else 0.0
    )
    recent_share = tier_slots["tier4_recent_band"] / total_slots if total_slots else 0.0
    weak_tiers = ("tier3_all_days_30m", "tier4_recent_band", "tier5_fallback")
    weak_share = (
        sum(tier_slots[tier] for tier in weak_tiers) / total_slots
        if total_slots
        else 1.0
    )
    provenance = summarize_training_provenance(
        all_rows=rows,
        selected_rows=[(sample.local, sample.cohort) for sample in selected_samples],
        policy=training_policy,
    )
    independent_ev = provenance.verified_share > 0
    exact_slots_qualified = sum(
        _policy_sample_count(values, training_policy, minimum_samples)
        >= minimum_samples
        for values in exact.values()
    )
    confidence_score, confidence, ceilings = _forecast_confidence(
        contributions,
        fallback_share,
        eligible_history_days=completeness["eligible_history_days"],
        complete_overnight_periods=completeness["complete_overnight_periods"],
        complete_daily_periods=completeness["complete_daily_periods"],
        exact_share=exact_share,
        weak_share=weak_share,
        low_ceiling_complete_days=low_ceiling_complete_days,
        medium_low_ceiling_complete_days=medium_low_ceiling_complete_days,
        weak_tier_share_ceiling=weak_tier_share_ceiling,
        prior_forecast_mape=prior_forecast_mape,
    )
    if total_slots == 0:
        confidence_score, confidence, ceilings = (
            70,
            "medium",
            ["zero_length_horizon_no_load_samples_required"],
        )
    if training_policy != "legacy_all_eligible" and provenance.unverified_share > 0:
        confidence_score = min(confidence_score, 79)
        if "unverified_ev_history_caps_medium" not in ceilings:
            ceilings.append("unverified_ev_history_caps_medium")
        if confidence_score >= 55:
            confidence = "medium"
        elif confidence_score >= 40:
            confidence = "medium_low"
        else:
            confidence = "low"
    diagnostics = DemandDiagnostics(
        total_observations_examined=len(rows),
        eligible_baseline_observations=len(samples),
        ineligible_observations_by_reason=dict(sorted(ineligible.items())),
        minimum_samples_per_weekday_slot=minimum_samples,
        historical_slots_qualified=tier_slots["tier1_exact"],
        slots_with_insufficient_matching_history=insufficient_exact,
        slots_with_no_matching_history=no_exact,
        matching_rule="Tier 1 requires exact local weekday and five-minute slot.",
        legacy_row_policy=(
            "Rows without an eligible baseline are excluded as "
            "legacy_or_unclassified; values are never reconstructed."
        ),
        samples_available_by_tier={
            "tier1_exact": sum(len(value) for value in exact.values()),
            "tier2_day_type_30m": sum(len(value) for value in day_type.values()),
            "tier3_all_days_30m": sum(len(value) for value in all_days.values()),
            "tier4_recent_band": sum(len(value) for value in recent_band.values()),
            "tier5_fallback": 0,
        },
        tier_contributions=contributions,
        fallback_share=None if total_slots == 0 else round(fallback_share, 3),
        eligible_history_days=completeness["eligible_history_days"],
        history_duration_days=completeness["history_duration_days"],
        complete_overnight_periods=completeness["complete_overnight_periods"],
        complete_daily_periods=completeness["complete_daily_periods"],
        exact_history_share=None if total_slots == 0 else round(exact_share, 3),
        grouped_history_share=None if total_slots == 0 else round(grouped_share, 3),
        recent_band_share=None if total_slots == 0 else round(recent_share, 3),
        configured_fallback_share=(
            None if total_slots == 0 else round(fallback_share, 3)
        ),
        weak_estimate_share=None if total_slots == 0 else round(weak_share, 3),
        independent_ev_telemetry_available=independent_ev,
        ev_contamination_risk=provenance.contamination_reason,
        known_ev_session_rows_excluded=sum(
            1
            for original in rows
            if dict(original).get("baseline_exclusion_reason")
            in {
                "known_ev_session_without_ac_power",
                "known_ev_session_without_ev_power",
                "ev_active_power_unknown",
            }
        ),
        direct_ev_power_rows_retained=sum(
            1
            for original in rows
            if dict(original).get("ev_power_w") is not None
            and bool(dict(original).get("baseline_training_eligible"))
        ),
        unidentified_ev_contamination_risk=(
            provenance.unidentified_ev_contamination_risk
        ),
        same_partial_day_samples_excluded=same_day_excluded,
        future_samples_excluded=future_excluded,
        prior_forecast_mape=prior_forecast_mape,
        training_policy=training_policy,
        training_sample_count=provenance.training_sample_count,
        training_cohort_counts={
            "verified_non_ev": provenance.verified_non_ev_count,
            "verified_ev_excluded": provenance.verified_ev_excluded_count,
            "direct_ev_separated": provenance.direct_ev_separated_count,
            "manual_historical_ev": provenance.manual_ev_excluded_count,
            "pre_ev_telemetry_unknown": provenance.pre_ev_unknown_count,
            "suspected_historical_ev": provenance.suspected_unreviewed_count,
            "unknown": provenance.unknown_count,
        },
        verified_share=provenance.verified_share,
        unverified_share=provenance.unverified_share,
        first_verified_ev_telemetry_utc=provenance.first_verified_ev_telemetry_utc,
        verified_history_start_utc=provenance.verified_history_start_utc,
        contamination_reason=provenance.contamination_reason,
        exact_slot_coverage_percent=round(exact_slots_qualified / 2016 * 100, 2),
        exact_slots_currently_qualified=exact_slots_qualified,
    )
    fallback_contributions = {
        band: FallbackContribution(
            configured_power_kw=band_powers[band],
            slot_count=fallback_slots[band],
            energy_kwh=round(fallback_energy[band], 3),
        )
        for band in FALLBACK_BANDS
        if fallback_slots[band] or fallback_mode == "banded"
    }
    tier_summary = ", ".join(
        f"{tier}={tier_slots[tier]}" for tier in TIERS if tier_slots[tier]
    )
    return DemandForecast(
        start_local=start_local,
        end_local=end_local,
        expected_energy_kwh=round(max(total_energy, 0.0), 3),
        history_sample_count=len(samples),
        historical_slot_count=total_slots - fallback_count,
        fallback_slot_count=fallback_count,
        fallback_mode=fallback_mode,
        fallback_contributions=fallback_contributions,
        slot_decisions=decisions,
        partial_slot_count=sum(slot.duration_minutes < 5 for slot in decisions),
        diagnostics=diagnostics,
        recent_adjustment=1.0,
        confidence=confidence,
        confidence_score=confidence_score,
        confidence_ceilings=ceilings,
        explanation=(
            f"Five-minute forecast tiers: {tier_summary or 'no slots'}. "
            f"Tier 2-4 values are broader contextual estimates, not exact household "
            f"patterns. Configured fallback share was "
            f"{'N/A' if total_slots == 0 else f'{fallback_share:.1%}'}."
        ),
    )


class _Sample:
    def __init__(
        self, local: datetime, power_kw: float, cohort: TrainingCohort
    ) -> None:
        self.local = local
        self.power_kw = power_kw
        self.cohort = cohort

    @property
    def verified_clean(self) -> bool:
        return self.cohort in {"verified_non_ev", "direct_ev_separated"}


def _eligible_samples(
    rows: list[Any], forecast_start: datetime
) -> tuple[list[_Sample], Counter[str], int, int]:
    samples: list[_Sample] = []
    ineligible: Counter[str] = Counter()
    same_day_excluded = 0
    future_excluded = 0
    for original in rows:
        row = dict(original)
        reason = _ineligibility_reason(row)
        if reason:
            ineligible[reason] += 1
            continue
        value = row.get("baseline_house_consumption_w", row.get("house_consumption_w"))
        local_value = row.get("observed_at_local")
        if value is None or local_value is None:
            ineligible["missing_baseline_or_timestamp"] += 1
            continue
        if materially_negative_household_demand(float(value)):
            ineligible["invalid_negative_household_demand"] += 1
            continue
        try:
            local = aware_datetime(local_value)
        except (TypeError, ValueError):
            ineligible["missing_baseline_or_timestamp"] += 1
            continue
        if local >= forecast_start:
            future_excluded += 1
            continue
        if local.date() == forecast_start.date():
            same_day_excluded += 1
            continue
        samples.append(
            _Sample(
                local,
                max(float(value), 0) / 1000,
                classify_training_cohort(row),
            )
        )
    return samples, ineligible, same_day_excluded, future_excluded


def _select_tier(
    *,
    exact_values: list[_Sample],
    day_type_values: list[_Sample],
    all_day_values: list[_Sample],
    recent_band_values: list[_Sample],
    tier1_minimum: int,
    tier2_minimum: int,
    tier3_minimum: int,
    tier4_minimum: int,
    training_policy: TrainingPolicy,
) -> tuple[ForecastTier, list[_Sample], str]:
    choices = (
        ("tier1_exact", exact_values, tier1_minimum),
        ("tier2_day_type_30m", day_type_values, tier2_minimum),
        ("tier3_all_days_30m", all_day_values, tier3_minimum),
        ("tier4_recent_band", recent_band_values, tier4_minimum),
    )
    for tier, values, required in choices:
        verified = [sample for sample in values if sample.verified_clean]
        if (
            training_policy in {"verified_preferred", "verified_only"}
            and len(verified) >= required
        ):
            return tier, verified, _tier_description(tier)
        if training_policy != "verified_only" and len(values) >= required:
            return tier, values, _tier_description(tier)
    return "tier5_fallback", [], _tier_description("tier5_fallback")


def _tier_description(tier: str) -> str:
    return {
        "tier1_exact": "Exact local weekday and five-minute slot mean.",
        "tier2_day_type_30m": "Weekday/weekend 30-minute bucket mean; broader context.",
        "tier3_all_days_30m": "All-days 30-minute bucket mean; broader context.",
        "tier4_recent_band": "Recent same-band median; not an exact time pattern.",
        "tier5_fallback": "Configured fallback assumption; not learned from history.",
    }[tier]


def _policy_sample_count(
    values: list[_Sample], policy: TrainingPolicy, required: int
) -> int:
    verified = sum(sample.verified_clean for sample in values)
    if policy == "verified_only":
        return verified
    if policy == "verified_preferred" and verified >= required:
        return verified
    return len(values)


def _ineligibility_reason(row: dict[str, Any]) -> str | None:
    if "telemetry_is_healthy" not in row and "baseline_training_eligible" not in row:
        return None
    if not bool(row.get("telemetry_is_healthy")):
        return "telemetry_unhealthy"
    if not bool(row.get("baseline_training_eligible")):
        return row.get("baseline_exclusion_reason") or "legacy_or_unclassified"
    if row.get("baseline_house_consumption_w") is None:
        return "baseline_value_missing"
    return None


def _fallback_powers(
    *, mode: FallbackMode, flat_kw: float, configured: dict[str, float] | None
) -> dict[str, float]:
    if mode == "flat":
        return {band: flat_kw for band in FALLBACK_BANDS}
    if configured is None or set(configured) != set(FALLBACK_BANDS):
        raise ValueError("banded fallback requires every configured time band")
    if any(value < 0 for value in configured.values()):
        raise ValueError("fallback power values must be non-negative")
    return configured


def _band_for_time(value: time) -> str:
    if value < time(6):
        return "overnight"
    if value < time(9):
        return "morning"
    if value < time(17):
        return "daytime"
    if value < time(22):
        return "evening"
    return "late_evening"


def _variability(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    centre = median(values)
    mad = median([abs(value - centre) for value in values])
    return mad / max(centre, 0.05)


def _history_completeness(
    samples: list[_Sample], required_fraction: float
) -> dict[str, int | float]:
    by_day: dict[Any, set[int]] = defaultdict(set)
    for sample in samples:
        by_day[sample.local.date()].add(
            sample.local.hour * 12 + sample.local.minute // 5
        )
    dates = sorted(by_day)
    complete_days = sum(
        len(slots) >= 288 * required_fraction for slots in by_day.values()
    )
    complete_overnights = sum(
        len({slot for slot in slots if slot < 72}) >= 72 * required_fraction
        for slots in by_day.values()
    )
    duration = (dates[-1] - dates[0]).days + 1 if dates else 0
    return {
        "eligible_history_days": len(dates),
        "history_duration_days": float(duration),
        "complete_overnight_periods": complete_overnights,
        "complete_daily_periods": complete_days,
    }


def _forecast_confidence(
    contributions: dict[str, TierContribution],
    fallback_share: float,
    *,
    eligible_history_days: int,
    complete_overnight_periods: int,
    complete_daily_periods: int,
    exact_share: float,
    weak_share: float,
    low_ceiling_complete_days: int,
    medium_low_ceiling_complete_days: int,
    weak_tier_share_ceiling: float,
    prior_forecast_mape: float | None,
) -> tuple[int, DemandConfidenceRating, list[str]]:
    total = sum(item.slot_count for item in contributions.values())
    if total == 0:
        return 0, "low", ["empty_horizon"]
    weights = {
        "tier1_exact": 1.0,
        "tier2_day_type_30m": 0.8,
        "tier3_all_days_30m": 0.65,
        "tier4_recent_band": 0.5,
        "tier5_fallback": 0.2,
    }
    quality = (
        sum(contributions[tier].slot_count * weights[tier] for tier in TIERS) / total
    )
    average_bucket_samples = (
        sum(item.sample_count for item in contributions.values()) / total
    )
    quality += min(average_bucket_samples / 20, 0.05)
    quality += min(eligible_history_days / 28, 1) * 0.05
    quality += min(complete_overnight_periods / 7, 1) * 0.03
    quality += min(complete_daily_periods / 7, 1) * 0.07
    variability = [
        item.average_variability
        for item in contributions.values()
        if item.average_variability is not None
    ]
    if variability and sum(variability) / len(variability) > 0.35:
        quality -= 0.15
    ages = [
        item.average_sample_age_days
        for item in contributions.values()
        if item.average_sample_age_days is not None
    ]
    if ages and sum(ages) / len(ages) > 30:
        quality -= 0.1
    if fallback_share > 0.5:
        quality -= 0.1
    if prior_forecast_mape is not None:
        if prior_forecast_mape > 0.30:
            quality -= 0.15
        elif prior_forecast_mape <= 0.15:
            quality += 0.05
    score = round(max(0.0, min(quality, 1.0)) * 100)
    ceilings: list[str] = []
    if complete_daily_periods < low_ceiling_complete_days:
        score = min(score, 39)
        ceilings.append(
            f"fewer_than_{low_ceiling_complete_days}_complete_days_caps_low"
        )
    elif complete_daily_periods < medium_low_ceiling_complete_days:
        score = min(score, 54)
        ceilings.append(
            f"fewer_than_{medium_low_ceiling_complete_days}_complete_days_caps_medium_low"
        )
    if exact_share == 0:
        score = min(score, 79)
        ceilings.append("zero_exact_slot_coverage_prevents_high")
    if weak_share > weak_tier_share_ceiling:
        score = min(score, 79)
        ceilings.append("majority_tier3_tier4_or_fallback_caps_medium")
    if score >= 80:
        rating: DemandConfidenceRating = "high"
    elif score >= 55:
        rating = "medium"
    elif score >= 40:
        rating = "medium_low"
    else:
        rating = "low"
    return score, rating, ceilings


def _floor_five_minutes(value: datetime) -> datetime:
    return value.replace(minute=(value.minute // 5) * 5, second=0, microsecond=0)

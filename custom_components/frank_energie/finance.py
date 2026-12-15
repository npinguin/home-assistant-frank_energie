"""Period-scoped finance projections of the SDK's nullable MonthInsights.

Keep the existing public finance keys, units and quality contract without
a second provider client, calculation engine or raw GraphQL observer.
The pinned SDK preserves missing/null numbers as None.
"""

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from python_frank_energie.models import MonthInsights

_AMSTERDAM = ZoneInfo("Europe/Amsterdam")


@dataclass(frozen=True, slots=True)
class MonthlyFinanceSnapshot:
    """Period attached to the API result so midnight cannot relabel old data."""

    month: str
    insights: MonthInsights
    retrieved_at: datetime
    # Selected-site contract truth prevents incomplete supplier totals.
    gas_expected: bool | None = None
    electricity_expected: bool | None = None


def month_keys(today: date) -> tuple[str, str]:
    """Current and last *calendar* month, including the January boundary."""
    first = today.replace(day=1)
    return first.strftime("%Y-%m"), (first - timedelta(days=1)).strftime("%Y-%m")


def month_bounds(month: str) -> tuple[date, date] | None:
    """Return [start, exclusive end) for a trusted YYYY-MM month."""
    try:
        start = date.fromisoformat(f"{month}-01")
        if start.strftime("%Y-%m") != month:
            return None
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
    except (TypeError, ValueError):
        return None
    return start, end


# Each numeric sensor has a *single* source field and a fixed known unit.
# For BE gas the Frank API may report kWh rather than m3: both are separate
# sensors, never silently converted without the calorific conversion factor.
_FIELDS: dict[str, tuple[str | None, str, str | None]] = {
    "electricity_costs": ("electricityDifference", "actualCosts", None),
    "electricity_kwh": ("electricityDifference", "actualUsage", "kwh"),
    "gas_costs": ("gasDifference", "actualCosts", None),
    "gas_kwh": ("gasDifference", "actualUsage", "kwh"),
    "gas_m3": ("gasDifference", "actualUsage", "m3"),
    "feed_in_costs": ("feedInDifference", "actualCosts", None),
    "feed_in_kwh": ("feedInDifference", "actualUsage", "kwh"),
    "actual_total": (None, "actualCostsUntilLastMeterReading", None),
    "expected_to_reading": (None, "expectedCostsUntilLastMeterReading", None),
    "expected_total": (None, "expectedCosts", None),
    "expected_electricity": (None, "expectedCostsElectricity", None),
    "expected_gas": (None, "expectedCostsGas", None),
    "expected_fixed": (None, "expectedCostsFixed", None),
    "expected_feed_in": (None, "expectedCostsFeedIn", None),
}


def _segment_quality(snapshot: MonthlyFinanceSnapshot, metric: str) -> str | None:
    """Require known contract and reported components for combined totals."""
    insights = snapshot.insights
    if metric.startswith("gas_") or metric == "expected_gas":
        if insights.gasExcluded is not False:
            return "gas_excluded_or_unverified"
    if metric not in ("actual_total", "expected_to_reading", "expected_total"):
        return None
    if (
        snapshot.electricity_expected is None
        or snapshot.gas_expected is None
        or not (snapshot.electricity_expected or snapshot.gas_expected)
    ):
        return "contract_unverified"
    if snapshot.gas_expected and insights.gasExcluded is not False:
        return "gas_excluded_from_total"
    for segment, contracted in (
        ("electricity", snapshot.electricity_expected),
        ("gas", snapshot.gas_expected),
    ):
        if contracted and not _segment_reported(insights, segment, metric):
            return f"{segment}_component_missing"
    return None


def _segment_reported(insights: MonthInsights, segment: str, metric: str) -> bool:
    """Check typed SDK fields, including genuine zero and excluding null."""
    if metric == "expected_total":
        fields = (getattr(insights, f"expectedCosts{segment.capitalize()}"),)
    else:
        difference = getattr(insights, f"{segment}Difference")
        fields = (
            getattr(difference, "actualCosts", None),
            getattr(difference, "actualUsage", None),
        )
    return all(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        for value in fields
    )


def finance_reading(
    snapshot: MonthlyFinanceSnapshot | None, metric: str
) -> tuple[float | None, str]:
    """Return (value, quality) with a fail-closed source contract."""
    if metric not in _FIELDS:
        raise ValueError(f"Unknown finance metric: {metric}")
    if snapshot is None:
        return None, "not_published"

    bounds = month_bounds(snapshot.month)
    if bounds is None:
        return None, "invalid_period"
    insights = snapshot.insights
    if insights.period != snapshot.month:
        return None, "invalid_period"
    # Full-month forecasts are tied to the requested period, not the
    # last meter reading. Actual/cutoff-based values still require a
    # plausible meter date, including a first-next-month final reading.
    forecast_metric = metric.startswith("expected_") and (
        metric != "expected_to_reading"
    )
    if not forecast_metric:
        meter_date = getattr(insights, "lastMeterReadingDate", None)
        if not isinstance(meter_date, datetime) or meter_date.tzinfo is None:
            return None, "missing_meter_date"
        start, end = bounds
        local_date = meter_date.astimezone(_AMSTERDAM).date()
        if not start <= local_date <= end:
            return None, "reading_outside_period"

    difference_name, field_name, required_unit = _FIELDS[metric]
    quality = _segment_quality(snapshot, metric)
    if quality is not None:
        return None, quality

    block = (
        insights
        if difference_name is None
        else getattr(insights, difference_name, None)
    )
    if block is None:
        return None, "missing_segment"

    if required_unit is not None:
        actual_unit = getattr(block, "unit", "")
        normalized = str(actual_unit).strip().lower().replace("³", "3")
        if normalized not in (
            {required_unit, "m^3"} if required_unit == "m3" else {required_unit}
        ):
            return None, "unit_mismatch"

    raw = getattr(block, field_name, None)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, "missing_value"
    number = float(raw)
    if not math.isfinite(number):
        return None, "invalid_value"

    return number, "available"


def finance_attributes(
    snapshot: MonthlyFinanceSnapshot | None, metric: str
) -> dict[str, object]:
    """Keep provenance and quality, never site references or account data."""
    value, quality = finance_reading(snapshot, metric)
    attrs: dict[str, object] = {
        "source": "Frank Energie monthInsights",
        "quality": quality,
        "zero_policy": "allow_only_source_verified_zero",
        "cost_scope": "provider_month_insights_not_reconciled_invoice",
        "raw_field_presence_verified": value is not None,
        "field_presence_evidence": "nullable_sdk_parser",
    }
    if snapshot is None:
        return attrs
    bounds = month_bounds(snapshot.month)
    if bounds is not None:
        attrs["period_start"] = bounds[0].isoformat()
        attrs["period_end_exclusive"] = bounds[1].isoformat()
    attrs["period"] = snapshot.month
    attrs["retrieved_at"] = snapshot.retrieved_at.isoformat()
    meter_date = getattr(snapshot.insights, "lastMeterReadingDate", None)
    if isinstance(meter_date, datetime):
        attrs["last_meter_reading"] = meter_date.isoformat()
    completeness = getattr(snapshot.insights, "meterReadingDayCompleteness", None)
    if isinstance(completeness, (float, int)) and not isinstance(completeness, bool):
        if math.isfinite(completeness):
            attrs["meter_reading_day_completeness"] = completeness
    if metric.startswith("gas_"):
        attrs["gas_excluded"] = bool(getattr(snapshot.insights, "gasExcluded", False))
    if value is not None:
        attrs["value_status"] = "provider_reported"
    return attrs


def finance_period_readiness(snapshot: MonthlyFinanceSnapshot | None) -> str:
    """Classify provider actual component coverage, not full household costs."""
    if snapshot is None:
        return "not_published"
    electricity = snapshot.electricity_expected
    gas = snapshot.gas_expected
    if electricity is None or gas is None or not (electricity or gas):
        return "contract_unverified"
    if electricity and finance_reading(snapshot, "electricity_costs")[0] is None:
        return "electricity_missing"
    if gas and finance_reading(snapshot, "gas_costs")[0] is None:
        return "gas_missing"
    if finance_reading(snapshot, "actual_total")[0] is None:
        return "provider_total_missing"
    return "provider_components_present"


def finance_period_readiness_attributes(
    snapshot: MonthlyFinanceSnapshot | None,
) -> dict[str, object]:
    """Explain component gaps without leaking money or account identifiers."""
    attrs: dict[str, object] = {
        "scope": "provider_monthly_components_not_all_in_household_bill",
        "invoice_reconciled": False,
        "quality": finance_period_readiness(snapshot),
        "electricity_cost_quality": finance_reading(snapshot, "electricity_costs")[1],
        "gas_cost_quality": finance_reading(snapshot, "gas_costs")[1],
        "provider_total_quality": finance_reading(snapshot, "actual_total")[1],
        "expected_total_quality": finance_reading(snapshot, "expected_total")[1],
    }
    if snapshot is not None:
        attrs["period"] = snapshot.month
        attrs["retrieved_at"] = snapshot.retrieved_at.isoformat()
    return attrs

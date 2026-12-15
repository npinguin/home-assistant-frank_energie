"""Regression coverage for restored Belgian provider contracts."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from python_frank_energie.models import (
    Connection,
    MarketPrices,
    MonthInsights,
    PriceData,
)

from custom_components.frank_energie import const
from custom_components.frank_energie.coordinator import (
    FrankEnergieCoordinator,
    FrankEnergiePriceCoordinator,
)
from custom_components.frank_energie.finance import (
    MonthlyFinanceSnapshot,
    finance_attributes,
    finance_period_readiness,
    finance_reading,
)
from custom_components.frank_energie.helpers import price_date_window
from custom_components.frank_energie.sensor import (
    FINANCE_SENSOR_TYPES,
    SENSOR_TYPES,
)


def _prices(start: datetime, hours: int) -> PriceData:
    """Parse real provider-shaped hourly records, including genuine zero."""
    return PriceData(
        [
            {
                "from": (start + timedelta(hours=index)).isoformat(),
                "till": (start + timedelta(hours=index + 1)).isoformat(),
                "marketPrice": 0.0,
                "perUnit": "kWh",
            }
            for index in range(hours)
        ],
        "gas",
    )


@pytest.mark.parametrize(
    ("day", "hours"),
    [
        (date(2026, 12, 16), 24),
        (date(2026, 3, 29), 23),
        (date(2026, 10, 25), 25),
    ],
)
def test_gas_summary_requires_actual_day_coverage(
    monkeypatch: pytest.MonkeyPatch, day: date, hours: int
) -> None:
    """Reject the six-hour publication and accept complete DST-aware data."""
    start, end = price_date_window(day)
    monkeypatch.setattr(
        "custom_components.frank_energie.sensor.dt_util.utcnow",
        lambda: start - timedelta(hours=12),
    )
    assert end - start == timedelta(hours=hours)
    keys = {
        "gas_tomorrow_avg",
        "gas_tomorrow_avg_market",
        "gas_tomorrow_avg_market_tax",
        "gas_tomorrow_avg_market_tax_markup",
        "gas_tomorrow_avg_all_in",
        "gas_tomorrow_min",
        "gas_tomorrow_max",
    }
    descriptions = [item for item in SENSOR_TYPES if item.key in keys]
    assert len(descriptions) == 7
    for count in (0, 6, hours - 1, hours):
        prices = _prices(start, count)
        for description in descriptions:
            assert description.value_fn({const.DATA_GAS: prices}) == (
                0.0 if count == hours else None
            )


def test_restored_meter_segment_identity() -> None:
    """Electricity remains primary regardless of gas connection order."""
    user = SimpleNamespace(
        connections=[
            Connection.from_dict({"segment": "GAS", "meterType": "SMR1"}),
            Connection.from_dict({"segment": "ELECTRICITY", "meterType": "SMR3"}),
        ]
    )
    description = next(item for item in SENSOR_TYPES if item.key == "meterType")
    data = {const.DATA_USER: user}
    assert description.value_fn(data) == "smr3"
    assert description.attr_fn(data)["meter_types_by_segment"] == {
        "gas": "smr1",
        "electricity": "smr3",
    }


def _snapshot(*, gas_excluded: bool) -> MonthlyFinanceSnapshot:
    """Use real nullable SDK parsing, not an invented raw-field observer."""
    insights = MonthInsights.from_dict(
        {
            "data": {
                "monthInsights": {
                    "_id": "synthetic|2026-11",
                    "lastMeterReadingDate": "2026-11-28",
                    "gasExcluded": gas_excluded,
                    "actualCostsUntilLastMeterReading": 4.0,
                    "electricityDifference": {
                        "actualCosts": 0.0,
                        "actualUsage": 4.0,
                        "unit": "kWh",
                    },
                    "feedInDifference": {
                        "actualCosts": -2.0,
                        "actualUsage": 3.0,
                        "unit": "kWh",
                    },
                }
            }
        }
    )
    assert insights is not None
    return MonthlyFinanceSnapshot(
        month="2026-11",
        insights=insights,
        retrieved_at=datetime(2026, 11, 29, tzinfo=UTC),
        gas_expected=True,
        electricity_expected=True,
    )


@pytest.mark.parametrize("gas_excluded", (True, False))
def test_finance_preserves_zero_sign_and_missing_gas(gas_excluded: bool) -> None:
    """A missing contracted gas segment never becomes a complete provider total."""
    snapshot = _snapshot(gas_excluded=gas_excluded)
    assert finance_reading(snapshot, "electricity_costs") == (0.0, "available")
    assert finance_reading(snapshot, "feed_in_costs") == (-2.0, "available")
    assert finance_reading(snapshot, "gas_costs")[0] is None
    assert finance_reading(snapshot, "actual_total")[0] is None
    assert finance_period_readiness(snapshot) == "gas_missing"
    assert (
        finance_attributes(snapshot, "electricity_costs")["raw_field_presence_verified"]
        is True
    )
    assert len(FINANCE_SENSOR_TYPES) == 25


def test_price_provenance_attributes_only_live_winners() -> None:
    """A cached object with identical timestamps must not inherit live evidence."""
    start = datetime(2026, 12, 15, tzinfo=UTC)
    fresh = _prices(start, 1)
    cached = _prices(start, 1)
    coordinator = MagicMock()
    coordinator._live_price_origins = {}
    FrankEnergieCoordinator._track_live_price_source(
        coordinator,
        MarketPrices(
            electricity=PriceData([], "electricity"), gas=fresh, energy_country="BE"
        ),
        "customer",
    )
    interval = (fresh.all[0].date_from, fresh.all[0].date_till)
    for series, origin in ((fresh, "customer"), (cached, "cached_unverified")):
        sources = FrankEnergiePriceCoordinator._published_price_origins(
            coordinator, {const.DATA_GAS: series}
        )
        assert sources[const.DATA_GAS][interval] == origin


@pytest.mark.parametrize(
    ("authenticated", "active", "proposition", "expected"),
    [
        (True, None, "MODEL", True),
        (True, "pt15m", "MODEL", False),
        (True, None, "DYNAMIC", False),
        (False, None, "MODEL", False),
    ],
)
def test_model_resolution_is_not_public_preference(
    authenticated: bool, active: str | None, proposition: str, expected: bool
) -> None:
    """Only a verified MODEL site without an active resolution permits either grain."""
    coordinator = SimpleNamespace(
        api=SimpleNamespace(is_authenticated=authenticated),
        api_resolution=active,
        settings_coordinator=SimpleNamespace(
            data={
                const.DATA_USER_SITES: SimpleNamespace(propositionType=proposition),
                const.DATA_DELIVERY_SITE: SimpleNamespace(segments={"ELECTRICITY"}),
            }
        ),
    )
    assert (
        FrankEnergiePriceCoordinator._customer_resolution_unverified(coordinator)
        is expected
    )

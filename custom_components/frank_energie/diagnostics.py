"""Diagnostics support for the Frank Energie integration."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from uuid import UUID
from zoneinfo import ZoneInfo

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from python_frank_energie.models import PriceData

from . import FrankEnergieEntryData
from .const import (
    CONF_MONTHLY_FINANCE_ENABLED,
    DATA_DELIVERY_SITE,
    DATA_ELECTRICITY,
    DATA_GAS,
    DATA_INVOICES,
    DATA_MONTH_INSIGHTS,
    DATA_MONTH_INSIGHTS_CURRENT,
    DATA_MONTH_INSIGHTS_PREVIOUS,
    DATA_MONTH_INSIGHTS_PERIOD,
    DATA_MONTH_INSIGHTS_FETCHED_AT,
    DATA_MONTH_SUMMARY,
    DATA_USAGE,
    TIMEZONE_AMSTERDAM,
)
from .finance import MonthlyFinanceSnapshot, finance_period_readiness
from .helpers import known_site_contracts, price_date_window, prices_covering_window

# Security: Keys redacted to prevent leaking credentials, personal data, and identifiers
# in exported diagnostics, fulfilling SPECS/redact_spec.md requirements.
TO_REDACT: set[str] = {
    CONF_ACCESS_TOKEN,
    CONF_TOKEN,
    CONF_USERNAME,
    CONF_PASSWORD,
    "Authorization",
    "authorization",
    "authToken",
    "bearer",
    "jwt",
    "refreshToken",
    "auth_token",
    "accessToken",
    "access_token",
    "refresh_token",
    "password",
    "passwd",
    "secret",
    "otp",
    "mfa_code",
    "username",
    "email",
    "phone",
    "mobile",
    "telephone",
    "address",
    "addressFormatted",
    "address_formatted",
    "street",
    "houseNumber",
    "houseNumberAddition",
    "postalCode",
    "postal_code",
    "zipCode",
    "city",
    "connectionAddress",
    "connection_address",
    "deliveryAddress",
    "delivery_address",
    "latitude",
    "longitude",
    "customer_id",
    "customerId",
    "customer_number",
    "customerNumber",
    "account_id",
    "accountId",
    "userId",
    "user_id",
    # Generic IDs are used by nested user, battery, vehicle, HVAC, and PV models.
    "id",
    "userCreatedAt",
    "personId",
    "title",
    "contract_id",
    "contractId",
    "contractReference",
    "contractNumber",
    "agreementId",
    "productName",
    "contractProductName",
    "site_reference",
    "siteReference",
    "site_title",
    "site_titles",
    "reference",
    "externalReference",
    "external_reference",
    "TotalAmount",
    "Total amount",
    "Total_amount",
    "total_costs_previous_year",
    "total_costs_this_year",
    "site_id",
    "siteId",
    "_id",
    "connection_id",
    "connectionId",
    "bankAccountNumber",
    "iban",
    "IBAN",
    "accountNumber",
    "account_number",
    "mandateId",
    "EAN",
    "ean",
    "connectionEAN",
    "connection_ean",
    "electricityEAN",
    "electricity_ean",
    "gasEAN",
    "gas_ean",
    "meteringPoint",
    "cluster",
    "firstName",
    "lastName",
    "fullName",
    "displayName",
    "emailAddress",
    "phoneNumber",
    "mobileNumber",
    "serial_number",
    "serialNumber",
    "deviceSerialNumber",
    "batterySerialNumber",
    "battery_id",
    "batteryId",
    "charger_id",
    "chargerId",
    "vehicle_id",
    "vehicleId",
    "vehicleIdentificationNumber",
    "device_id",
    "deviceId",
    "hardwareId",
    "installation_id",
    "installationId",
    "pvSystemId",
    "providerAccountId",
    "providerUserId",
    "vin",
    "inverter_serial_numbers",
    "ip",
    "ipv4",
    "ipv6",
    "mac",
    "macAddress",
    "hostname",
}


def _serialize(value: object) -> object:
    """Convert objects into diagnostics-safe structures."""
    if value is None:
        return None

    if isinstance(value, Enum):
        return value.value

    if isinstance(value, Decimal):
        return str(value)

    if isinstance(value, (datetime, date, time)):
        return value.isoformat()

    if isinstance(value, UUID):
        return str(value)

    if isinstance(value, bytes):
        return value.hex()

    if isinstance(value, (set, frozenset)):
        return [_serialize(item) for item in sorted(value, key=str)]

    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _serialize(getattr(value, field.name))
            for field in fields(value)
        }

    if isinstance(value, dict):
        return {str(key): _serialize(val) for key, val in value.items()}

    if isinstance(value, list):
        return [_serialize(item) for item in value]

    if isinstance(value, tuple):
        return [_serialize(item) for item in value]

    if hasattr(value, "__dict__"):
        return {
            key: _serialize(val)
            for key, val in vars(value).items()
            if not key.startswith("_")
        }

    return value


def _coordinator_status(coordinator: object | None) -> dict[str, object]:
    """Report transport health without exporting the provider object."""
    if coordinator is None:
        return {}
    return {
        "last_update_success": getattr(coordinator, "last_update_success", False),
        "update_interval": str(getattr(coordinator, "update_interval", None)),
    }


def _price_window_status(
    series: PriceData | None, day: date, *, gas_publication: bool = False
) -> dict[str, object]:
    """Report observed coverage and native interval durations, never price amounts."""
    start, end = price_date_window(day, tomorrow_gas=gas_publication)
    periods = (
        [
            price
            for price in series.all
            if price.date_from < end and price.date_till > start
        ]
        if isinstance(series, PriceData)
        else []
    )
    return {
        "slots": len(periods),
        "complete": bool(prices_covering_window(series, start, end))
        if isinstance(series, PriceData)
        else False,
        "duration_minutes": sorted(
            {
                int((price.date_till - price.date_from).total_seconds() // 60)
                for price in periods
            }
        ),
    }


def _price_evidence(data: object) -> dict[str, object]:
    """Keep distinct full-day and gas publication-window evidence."""
    if not isinstance(data, dict):
        return {}
    today = dt_util.utcnow().astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
    tomorrow = today + timedelta(days=1)
    result: dict[str, object] = {}
    for key in (DATA_ELECTRICITY, DATA_GAS):
        if key not in data:
            continue
        series = data[key]
        evidence = {
            "today": _price_window_status(series, today),
            "tomorrow": _price_window_status(series, tomorrow),
        }
        if key == DATA_GAS:
            evidence["tomorrow_publication_window"] = _price_window_status(
                series, tomorrow, gas_publication=True
            )
        result[key] = evidence
    return result


def _settings_evidence(coordinator: object | None) -> dict[str, object]:
    """Use the settings owner, not the price coordinator's partial data."""
    data = getattr(coordinator, "data", None)
    if not isinstance(data, dict):
        return _coordinator_status(coordinator)
    contracts = known_site_contracts(data.get(DATA_DELIVERY_SITE))
    return {
        **_coordinator_status(coordinator),
        "selected_site_verified": contracts is not None,
        "contracts": sorted(contracts) if contracts is not None else None,
    }


def _statistics_evidence(coordinator: object | None) -> dict[str, object]:
    """Expose period and publication readiness without customer amounts."""
    data = getattr(coordinator, "data", None)
    result = _coordinator_status(coordinator)
    if not isinstance(data, dict):
        return result
    result.update(
        {
            "month_summary_present": data.get(DATA_MONTH_SUMMARY) is not None,
            "usage_present": data.get(DATA_USAGE) is not None,
            "month_insights_present": data.get(DATA_MONTH_INSIGHTS) is not None,
            "month_insights_period": data.get(DATA_MONTH_INSIGHTS_PERIOD),
            "month_insights_fetched_at": _serialize(
                data.get(DATA_MONTH_INSIGHTS_FETCHED_AT)
            ),
        }
    )
    for key in (DATA_MONTH_INSIGHTS_CURRENT, DATA_MONTH_INSIGHTS_PREVIOUS):
        snapshot = data.get(key)
        if isinstance(snapshot, MonthlyFinanceSnapshot):
            result[key] = {
                "period": snapshot.month,
                "retrieved_at": snapshot.retrieved_at.isoformat(),
                "readiness": finance_period_readiness(snapshot),
            }
        else:
            result[key] = {"readiness": "not_published"}
    return result


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, object]:
    """Return redacted config-entry diagnostics, including optional HVAC counts."""

    runtime_data: FrankEnergieEntryData | None = getattr(entry, "runtime_data", None)
    coordinator = getattr(runtime_data, "coordinator", None)
    invoice_coordinator = getattr(runtime_data, "invoice_coordinator", None)
    settings_coordinator = getattr(runtime_data, "settings_coordinator", None)
    statistics_coordinator = getattr(runtime_data, "statistics_coordinator", None)
    invoice_data = getattr(invoice_coordinator, "data", None)

    diagnostics: dict[str, object] = {
        "entry": {
            "options": {
                CONF_MONTHLY_FINANCE_ENABLED: entry.options.get(
                    CONF_MONTHLY_FINANCE_ENABLED, False
                )
                is True,
            },
            "data": {
                "configured": bool(entry.data),
                "site_selected": bool(entry.data.get("site_reference")),
            },
        },
        "coordinator": (
            {
                "last_update_success": getattr(
                    coordinator, "last_update_success", False
                ),
                "update_interval": str(getattr(coordinator, "update_interval", None)),
                "site_reference": getattr(coordinator, "site_reference", None),
                "country_code": getattr(coordinator, "country_code", None),
                "user_country": getattr(coordinator, "_user_country", None),
                "resolution": getattr(coordinator, "resolution", None),
                "api_resolution": getattr(coordinator, "api_resolution", None),
                "user_electricity_enabled": getattr(
                    settings_coordinator, "user_electricity_enabled", None
                ),
                "user_gas_enabled": getattr(
                    settings_coordinator, "user_gas_enabled", None
                ),
                "last_fetch_today": getattr(coordinator, "last_fetch_today", None),
                "last_fetch_tomorrow": getattr(
                    coordinator, "last_fetch_tomorrow", None
                ),
                "has_cached_prices": (
                    getattr(coordinator, "cached_prices", None) is not None
                ),
                "has_cached_today": (
                    getattr(coordinator, "cached_prices_today", None) is not None
                ),
                "has_cached_tomorrow": (
                    getattr(coordinator, "cached_prices_tomorrow", None) is not None
                ),
                "resolution_change_pending": getattr(
                    coordinator, "_resolution_change_pending", False
                ),
            }
            if coordinator is not None
            else {}
        ),
        "raw_provider_payloads": "omitted_for_privacy",
        "data": _price_evidence(getattr(coordinator, "data", None)),
        "cached_prices": (
            "omitted_for_privacy"
            if getattr(coordinator, "cached_prices", None) is not None
            else None
        ),
        "coordinator_evidence": {
            "settings": _settings_evidence(settings_coordinator),
            "statistics": _statistics_evidence(statistics_coordinator),
        },
        "battery_session_coordinators": len(
            getattr(runtime_data, "battery_session_coordinators", {})
        ),
        "invoice_coordinator": {
            "last_update_success": (
                getattr(invoice_coordinator, "last_update_success", False)
                if invoice_coordinator is not None
                else False
            ),
            "update_interval": (
                str(invoice_coordinator.update_interval)
                if invoice_coordinator is not None
                else None
            ),
            "has_cached_invoices": (
                isinstance(invoice_data, dict)
                and invoice_data.get(DATA_INVOICES) is not None
            ),
        },
    }

    if (
        smart_hvac := getattr(runtime_data, "smart_hvac_coordinator", None)
    ) is not None:
        snapshot = getattr(smart_hvac, "data", None)
        diagnostics["smart_hvac"] = {
            "last_update_success": getattr(smart_hvac, "last_update_success", False),
            "device_count": (
                len(snapshot.devices)
                if snapshot is not None
                and getattr(snapshot, "devices", None) is not None
                else None
            ),
            "connection_request_count": (
                len(snapshot.requests)
                if snapshot is not None
                and getattr(snapshot, "requests", None) is not None
                else None
            ),
        }

    return async_redact_data(diagnostics, TO_REDACT)

"""Sensors for the Octopus Kraken integration."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import OctopusKrakenConfigEntry, day_bounds
from .entity import OctopusEntity
from .models import (
    FlexEvent,
    RatePeriod,
    active_event,
    clip_periods,
    next_joined_event,
    next_rate_change,
    rate_at,
    sum_between,
    summarise_rates,
    upcoming_events,
)

RATE_UNIT = "p/kWh"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OctopusKrakenConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    rt = entry.runtime_data
    async_add_entities(
        [
            # Rates
            RatesDaySensor(rt.rates, entry, "rates_day_before_yesterday", "Rates day before yesterday", -2),
            RatesDaySensor(rt.rates, entry, "rates_yesterday", "Rates yesterday", -1),
            RatesDaySensor(rt.rates, entry, "rates_today", "Rates today", 0),
            RatesDaySensor(rt.rates, entry, "rates_tomorrow", "Rates tomorrow", 1),
            CurrentRateSensor(rt.rates, entry),
            # Consumption
            ConsumptionSensor(rt.consumption, entry, "consumption_day_before_yesterday", "Consumption day before yesterday", -2),
            ConsumptionSensor(rt.consumption, entry, "consumption_yesterday", "Consumption yesterday", -1),
            ConsumptionSensor(rt.consumption, entry, "consumption_today", "Consumption today", 0),
            # Power Up / Power Down windows
            WindowSensor(rt.flex, entry, "power_up_window", "Power Up window", "power_up"),
            WindowSensor(rt.flex, entry, "power_down_window", "Power Down window", "power_down"),
            # Octoplus + API usage
            OctoplusSensor(rt.flex, entry),
            ApiPointsSensor(rt.flex, entry, rt.api),
        ]
    )


def _fmt(value: datetime | None) -> str | None:
    return dt_util.as_local(value).isoformat() if value else None


def _rate_dict(p: RatePeriod) -> dict[str, Any]:
    return {
        "start": _fmt(p.start),
        "end": _fmt(p.end),
        "value_inc_vat": round(p.value_inc_vat, 4),
        "value_exc_vat": round(p.value_exc_vat, 4),
    }


def _event_dict(e: FlexEvent) -> dict[str, Any]:
    return {
        "code": e.code,
        "name": e.name,
        "start": _fmt(e.start),
        "end": _fmt(e.end),
        "joined": e.joined,
    }


# --------------------------------------------------------------------------
# Rates
# --------------------------------------------------------------------------
class RatesDaySensor(OctopusEntity, SensorEntity):
    """Average unit rate for one local day. The full half-hourly list is an attribute.

    State is the time-weighted average in p/kWh incl. VAT. For a tomorrow that has
    not been published yet the state is unknown.
    """

    _attr_native_unit_of_measurement = RATE_UNIT
    _attr_icon = "mdi:cash-clock"
    # Big list: keep it in the live state but out of the recorder database.
    _unrecorded_attributes = frozenset({"rates"})

    def __init__(self, coordinator, entry, key: str, name: str, offset: int) -> None:
        super().__init__(coordinator, entry, key, name)
        self._offset = offset

    def _periods(self) -> list[RatePeriod]:
        day = dt_util.now().date() + timedelta(days=self._offset)
        start, end = day_bounds(day)
        return clip_periods(self.coordinator.data.periods, start, end)

    @property
    def native_value(self) -> float | None:
        summary = summarise_rates(self._periods())
        return summary["average_inc_vat"] if summary else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        periods = self._periods()
        summary = summarise_rates(periods) or {}
        standing: dict[str, Any] = {}
        if self._offset <= 0:  # today and earlier only
            start, end = day_bounds(dt_util.now().date() + timedelta(days=self._offset))
            charge = summarise_rates(
                clip_periods(self.coordinator.data.standing_charges, start, end)
            )
            standing = {
                "standing_charge_inc_vat": charge["average_inc_vat"] if charge else None,
                "standing_charge_exc_vat": charge["average_exc_vat"] if charge else None,
            }
        return {
            **standing,
            "date": (dt_util.now().date() + timedelta(days=self._offset)).isoformat(),
            "min_inc_vat": summary.get("min_inc_vat"),
            "max_inc_vat": summary.get("max_inc_vat"),
            "average_exc_vat": summary.get("average_exc_vat"),
            "period_count": summary.get("period_count", 0),
            "tariff_code": self.coordinator.data.tariff_code,
            "rates": [_rate_dict(p) for p in periods],
        }


class CurrentRateSensor(OctopusEntity, SensorEntity):
    """The rate in force right now (updates on the exact half-hour boundary)."""

    _attr_native_unit_of_measurement = RATE_UNIT
    _attr_icon = "mdi:flash"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator, entry, "rate_current", "Rate current")

    @property
    def native_value(self) -> float | None:
        p = rate_at(self.coordinator.data.periods, dt_util.utcnow())
        return round(p.value_inc_vat, 4) if p else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        periods = self.coordinator.data.periods
        change = next_rate_change(periods, now)
        upcoming = rate_at(periods, change) if change else None
        return {
            "value_exc_vat": round(p.value_exc_vat, 4) if (p := rate_at(periods, now)) else None,
            "next_change": _fmt(change),
            "next_rate_inc_vat": round(upcoming.value_inc_vat, 4) if upcoming else None,
        }


# --------------------------------------------------------------------------
# Consumption
# --------------------------------------------------------------------------
class ConsumptionSensor(OctopusEntity, SensorEntity):
    """Total kWh for a local day.

    No state_class on purpose: these values are re-labelled at midnight and
    Octopus back-fills data, which would confuse long-term statistics.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _unrecorded_attributes = frozenset({"intervals"})

    def __init__(self, coordinator, entry, key: str, name: str, offset: int) -> None:
        super().__init__(coordinator, entry, key, name)
        self._offset = offset

    def _total(self) -> tuple[float, int] | None:
        day = dt_util.now().date() + timedelta(days=self._offset)
        start, end = day_bounds(day)
        return sum_between(self.coordinator.data.intervals, start, end)

    @property
    def native_value(self) -> float | None:
        total = self._total()
        return total[0] if total else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        day = dt_util.now().date() + timedelta(days=self._offset)
        start, end = day_bounds(day)
        chosen = [i for i in self.coordinator.data.intervals if start <= i.start < end]
        return {
            "date": day.isoformat(),
            "interval_count": len(chosen),
            "latest_interval_end": _fmt(chosen[-1].end) if chosen else None,
            "intervals": [
                {"start": _fmt(i.start), "end": _fmt(i.end), "kwh": i.kwh} for i in chosen
            ],
        }


# --------------------------------------------------------------------------
# Power Up / Power Down windows
# --------------------------------------------------------------------------
class WindowSensor(OctopusEntity, SensorEntity):
    """Start time of the window in progress, or else the next one.

    Octopus can offer several candidate windows (for example weekend Power Up
    hours) of which you book one, so each event carries a 'joined' flag, and
    next_joined_* attributes point at the one you are actually part of.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:flash-alert-outline"
    _unrecorded_attributes = frozenset({"upcoming"})

    def __init__(self, coordinator, entry, key: str, name: str, attr: str) -> None:
        super().__init__(coordinator, entry, key, name)
        self._attr = attr

    def _events(self) -> list[FlexEvent]:
        return getattr(self.coordinator.data, self._attr)

    @property
    def native_value(self) -> datetime | None:
        events = upcoming_events(self._events(), dt_util.utcnow(), limit=1)
        return events[0].start if events else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        events = self._events()
        upcoming = upcoming_events(events, now)
        first = upcoming[0] if upcoming else None
        joined = next_joined_event(events, now)
        return {
            "in_progress": bool(active_event(events, now)),
            "end": _fmt(first.end) if first else None,
            "name": first.name if first else None,
            "code": first.code if first else None,
            "joined": first.joined if first else None,
            "next_joined_start": _fmt(joined.start) if joined else None,
            "next_joined_end": _fmt(joined.end) if joined else None,
            "upcoming": [_event_dict(e) for e in upcoming],
        }


# --------------------------------------------------------------------------
# Octoplus + API usage
# --------------------------------------------------------------------------
class OctoplusSensor(OctopusEntity, SensorEntity):
    """Octoplus enrolment status (e.g. ENROLLED) with the other flags as attributes."""

    _attr_icon = "mdi:octagram"

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator, entry, "octoplus_status", "Octoplus status")

    @property
    def native_value(self) -> str | None:
        info = self.coordinator.data.octoplus
        return info.get("enrollmentStatus") if info else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        info = self.coordinator.data.octoplus or {}
        return {
            "is_loyalty_points_user": info.get("isLoyaltyPointsUser"),
            "should_use_v2": info.get("shouldUseV2"),
        }


class ApiPointsSensor(OctopusEntity, SensorEntity):
    """Remaining GraphQL points this hour, plus the integration's own call counters.

    Octopus only meters GraphQL (an hourly points allowance); the REST API has
    no usage endpoint, so for REST we just count our own calls.
    """

    _attr_icon = "mdi:api"
    _attr_native_unit_of_measurement = "points"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry, api) -> None:
        super().__init__(coordinator, entry, "api_points_remaining", "API points remaining")
        self._api = api

    @property
    def native_value(self) -> int | None:
        limit = self.coordinator.data.rate_limit
        return limit.get("remainingPoints") if limit else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        limit = self.coordinator.data.rate_limit or {}
        ttl = limit.get("ttl")
        return {
            "points_limit": limit.get("limit"),
            "points_used": limit.get("usedPoints"),
            "is_blocked": limit.get("isBlocked"),
            "allowance_resets_at": (
                _fmt(datetime.fromtimestamp(ttl, tz=timezone.utc)) if ttl else None
            ),
            "rest_calls_since_start": self._api.rest_calls,
            "graphql_calls_since_start": self._api.graphql_calls,
            "last_success": _fmt(self._api.last_success),
            "last_error": self._api.last_error,
        }

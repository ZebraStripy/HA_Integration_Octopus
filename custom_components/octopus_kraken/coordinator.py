"""Data coordinators for the Octopus Kraken integration.

Three coordinators, because the data has very different freshness needs:

* RatesCoordinator        - REST. One call covers yesterday..tomorrow and is cached
                            hard: refetched on a new day, every 6 h, or every 30 min
                            after 16:00 while tomorrow's prices are still missing.
* ConsumptionCoordinator  - REST. Polled every 30 min (smart-meter data lags anyway).
* FlexCoordinator         - GraphQL. Power Up / Power Down windows, Octoplus status
                            and our API points budget, polled every 15 min.

Each coordinator also sets a timer for the next "boundary" (a rate period or window
starting/ending, or midnight) so entities re-render exactly on time without extra
API calls.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Generic, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import OctopusApi, OctopusApiError, OctopusAuthError
from .const import (
    CONSUMPTION_POLL,
    DOMAIN,
    GRAPHQL_POLL,
    RATES_MAX_AGE,
    RATES_POLL,
    TOMORROW_RATES_FROM_HOUR,
)
from .models import (
    ConsumptionInterval,
    FlexEvent,
    RatePeriod,
    clip_periods,
    parse_consumption,
    parse_events,
    parse_rates,
)

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Local-midnight to local-midnight for a calendar day (DST safe)."""
    return (
        dt_util.start_of_local_day(day),
        dt_util.start_of_local_day(day + timedelta(days=1)),
    )


# --------------------------------------------------------------------------
# Data containers
# --------------------------------------------------------------------------
@dataclass
class RatesData:
    periods: list[RatePeriod]
    fetched_at: datetime
    for_date: date  # the local "today" this data was fetched for
    tariff_code: str
    standing_charges: list[RatePeriod] = field(default_factory=list)  # p/day


@dataclass
class ConsumptionData:
    intervals: list[ConsumptionInterval]
    fetched_at: datetime
    for_date: date


@dataclass
class FlexData:
    power_up: list[FlexEvent]
    power_down: list[FlexEvent]
    octoplus: dict[str, Any] | None
    rate_limit: dict[str, Any] | None
    fetched_at: datetime


# --------------------------------------------------------------------------
# Base class
# --------------------------------------------------------------------------
class OctopusCoordinator(DataUpdateCoordinator[T], Generic[T]):
    """Adds error mapping and the 'tick at the next boundary' timer."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: OctopusApi,
        name: str,
        interval: timedelta,
    ) -> None:
        super().__init__(
            hass, _LOGGER, name=f"{DOMAIN} {name}", update_interval=interval, config_entry=entry
        )
        self.api = api
        self._unsub_boundary: CALLBACK_TYPE | None = None
        entry.async_on_unload(self._cancel_boundary)

    # Subclasses implement these -------------------------------------------
    async def _async_fetch(self) -> T:
        raise NotImplementedError

    def _next_boundary(self, now: datetime) -> datetime | None:
        return None

    def _refresh_on_boundary(self) -> bool:
        """True if hitting the boundary should trigger a real refresh."""
        return False

    # Machinery --------------------------------------------------------------
    async def _async_update_data(self) -> T:
        try:
            data = await self._async_fetch()
        except OctopusAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OctopusApiError as err:
            raise UpdateFailed(str(err)) from err
        self._schedule_boundary()
        return data

    def _cancel_boundary(self) -> None:
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None

    def _schedule_boundary(self) -> None:
        self._cancel_boundary()
        when = self._next_boundary(dt_util.utcnow())
        if when is not None:
            self._unsub_boundary = async_track_point_in_utc_time(
                self.hass, self._async_boundary, when
            )

    async def _async_boundary(self, _now: datetime) -> None:
        self._unsub_boundary = None
        if self.data is not None and self._refresh_on_boundary():
            await self.async_refresh()
        else:
            self.async_update_listeners()  # re-render entities, no network call
        self._schedule_boundary()


def _next_local_midnight() -> datetime:
    return day_bounds(dt_util.now().date())[1]


# --------------------------------------------------------------------------
# Rates
# --------------------------------------------------------------------------
class RatesCoordinator(OctopusCoordinator[RatesData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: OctopusApi) -> None:
        super().__init__(hass, entry, api, "rates", RATES_POLL)

    async def _async_fetch(self) -> RatesData:
        now = dt_util.now()
        today = now.date()
        current = self.data

        if current is not None and current.for_date == today:
            tomorrow_start, tomorrow_end = day_bounds(today + timedelta(days=1))
            missing_tomorrow = (
                now.hour >= TOMORROW_RATES_FROM_HOUR
                and not clip_periods(current.periods, tomorrow_start, tomorrow_end)
            )
            if (now - current.fetched_at) < RATES_MAX_AGE and not missing_tomorrow:
                return current  # cached - no network call

        try:
            meter = await self.api.async_get_meter_info()
            start = day_bounds(today - timedelta(days=2))[0]
            end = day_bounds(today + timedelta(days=1))[1]
            results = await self.api.async_get_rates(meter, start, end)
        except OctopusApiError as err:
            if current is not None and current.for_date == today:
                _LOGGER.warning("Rates refresh failed, keeping cached rates: %s", err)
                return current
            raise
        try:
            standing = parse_rates(
                await self.api.async_get_standing_charges(meter, start, end)
            )
        except OctopusApiError as err:
            _LOGGER.warning("Standing charge refresh failed: %s", err)
            standing = current.standing_charges if current is not None else []
        return RatesData(parse_rates(results), now, today, meter.tariff_code, standing)

    def _next_boundary(self, now: datetime) -> datetime | None:
        edges = [_next_local_midnight()]
        if self.data:
            for p in self.data.periods:
                edges.append(p.start)
                if p.end is not None:
                    edges.append(p.end)
        later = [e for e in edges if e > now]
        return min(later) if later else None

    def _refresh_on_boundary(self) -> bool:
        return self.data is not None and self.data.for_date != dt_util.now().date()


# --------------------------------------------------------------------------
# Consumption
# --------------------------------------------------------------------------
class ConsumptionCoordinator(OctopusCoordinator[ConsumptionData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: OctopusApi) -> None:
        super().__init__(hass, entry, api, "consumption", CONSUMPTION_POLL)

    async def _async_fetch(self) -> ConsumptionData:
        now = dt_util.now()
        today = now.date()
        try:
            meter = await self.api.async_get_meter_info()
            start = day_bounds(today - timedelta(days=2))[0]
            end = day_bounds(today)[1]
            results = await self.api.async_get_consumption(meter, start, end)
        except OctopusApiError as err:
            if self.data is not None and self.data.for_date == today:
                _LOGGER.warning("Consumption refresh failed, keeping cached data: %s", err)
                return self.data
            raise
        return ConsumptionData(parse_consumption(results), now, today)

    def _next_boundary(self, now: datetime) -> datetime | None:
        return _next_local_midnight()  # roll "today"/"yesterday" over at midnight

    def _refresh_on_boundary(self) -> bool:
        return True


# --------------------------------------------------------------------------
# GraphQL: Power Up / Power Down, Octoplus, API budget
# --------------------------------------------------------------------------
class FlexCoordinator(OctopusCoordinator[FlexData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: OctopusApi) -> None:
        super().__init__(hass, entry, api, "graphql", GRAPHQL_POLL)
        self._reported_errors: set[str] = set()

    async def _async_fetch(self) -> FlexData:
        meter = await self.api.async_get_meter_info()
        raw = await self.api.async_get_flex_data(meter.mpan)

        # Log each distinct field-level error once, not every 15 minutes.
        for message in raw["errors"]:
            if message not in self._reported_errors:
                self._reported_errors.add(message)
                _LOGGER.warning("Octopus GraphQL field error: %s", message)

        return FlexData(
            power_up=parse_events(raw.get("powerUp")),
            power_down=parse_events(raw.get("powerDown")),
            octoplus=raw.get("octoplus"),
            rate_limit=raw.get("rate_limit"),
            fetched_at=dt_util.now(),
        )

    def _next_boundary(self, now: datetime) -> datetime | None:
        if not self.data:
            return None
        edges = [
            edge
            for event in (*self.data.power_up, *self.data.power_down)
            for edge in (event.start, event.end)
            if edge > now
        ]
        return min(edges) if edges else None


# --------------------------------------------------------------------------
# Runtime data stored on the config entry
# --------------------------------------------------------------------------
@dataclass
class RuntimeData:
    api: OctopusApi
    rates: RatesCoordinator
    consumption: ConsumptionCoordinator
    flex: FlexCoordinator


OctopusKrakenConfigEntry = ConfigEntry[RuntimeData]

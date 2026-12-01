"""Octopus Kraken: Octopus Energy rates, consumption, Power Up/Down and API usage."""
from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import OctopusApi
from .const import CONF_ACCOUNT, CONF_API_KEY
from .coordinator import (
    ConsumptionCoordinator,
    FlexCoordinator,
    OctopusKrakenConfigEntry,
    RatesCoordinator,
    RuntimeData,
)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: OctopusKrakenConfigEntry) -> bool:
    api = OctopusApi(
        async_get_clientsession(hass), entry.data[CONF_ACCOUNT], entry.data[CONF_API_KEY]
    )
    rates = RatesCoordinator(hass, entry, api)
    consumption = ConsumptionCoordinator(hass, entry, api)
    flex = FlexCoordinator(hass, entry, api)

    # Sequential on purpose: the first one caches the meter lookup and the
    # GraphQL token that the others then reuse.
    await rates.async_config_entry_first_refresh()
    await consumption.async_config_entry_first_refresh()
    await flex.async_config_entry_first_refresh()

    entry.runtime_data = RuntimeData(api=api, rates=rates, consumption=consumption, flex=flex)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OctopusKrakenConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

"""Base entity for the Octopus Kraken integration."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from .const import DOMAIN
from .coordinator import OctopusKrakenConfigEntry


class OctopusEntity(CoordinatorEntity):
    """All entities hang off one device and use the has_entity_name pattern.

    Entity IDs come out as e.g. sensor.octopus_kraken_rates_today.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        entry: OctopusKrakenConfigEntry,
        key: str,
        name: str,
    ) -> None:
        super().__init__(coordinator)
        account = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{account}_{key}"
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, account)},
            name="Octopus Kraken",
            manufacturer="Octopus Energy",
            model=f"Account {account}",
            entry_type=DeviceEntryType.SERVICE,
        )

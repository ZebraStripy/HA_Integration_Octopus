"""Binary sensors for the Octopus Kraken integration."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import OctopusKrakenConfigEntry
from .entity import OctopusEntity
from .models import FlexEvent, active_event


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OctopusKrakenConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    flex = entry.runtime_data.flex
    async_add_entities(
        [
            WindowActiveSensor(flex, entry, "power_up_active", "Power Up active", "power_up"),
            WindowActiveSensor(flex, entry, "power_down_active", "Power Down active", "power_down"),
            ApiBlockedSensor(flex, entry),
        ]
    )


class WindowActiveSensor(OctopusEntity, BinarySensorEntity):
    """On while a window you have joined is in progress.

    The coordinator ticks exactly at window start/end, so this flips on time
    without polling. 'in_window' is true for any window (joined or not).
    """

    _attr_icon = "mdi:flash"

    def __init__(self, coordinator, entry, key: str, name: str, attr: str) -> None:
        super().__init__(coordinator, entry, key, name)
        self._attr = attr

    def _events(self) -> list[FlexEvent]:
        return getattr(self.coordinator.data, self._attr)

    @property
    def is_on(self) -> bool:
        return active_event(self._events(), dt_util.utcnow(), joined_only=True) is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        any_window = active_event(self._events(), dt_util.utcnow())
        return {
            "in_window": any_window is not None,
            "window_end": (
                dt_util.as_local(any_window.end).isoformat() if any_window else None
            ),
            "joined": any_window.joined if any_window else None,
        }


class ApiBlockedSensor(OctopusEntity, BinarySensorEntity):
    """On (problem) if Octopus has blocked us for using up the hourly points allowance."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator, entry) -> None:
        super().__init__(coordinator, entry, "api_blocked", "API blocked")

    @property
    def is_on(self) -> bool | None:
        limit = self.coordinator.data.rate_limit
        return bool(limit.get("isBlocked")) if limit else None

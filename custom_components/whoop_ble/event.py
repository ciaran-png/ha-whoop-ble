"""The double tap of a WHOOP strap."""

import datetime as dt

from homeassistant.components.event import (
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import WhoopConfigEntry, WhoopCoordinator
from .entity import WhoopEntity, async_remove_stale_entities

PARALLEL_UPDATES = 0

EVENT_DOUBLE_TAP = "double_tap"

DOUBLE_TAP = EventEntityDescription(
    key="double_tap",
    device_class=EventDeviceClass.BUTTON,
    event_types=[EVENT_DOUBLE_TAP],
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WhoopConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the double tap event of a standalone strap."""
    coordinator = entry.runtime_data
    keys = [DOUBLE_TAP.key] if coordinator.standalone else []
    async_remove_stale_entities(hass, coordinator, "event", keys)
    if keys:
        async_add_entities([WhoopDoubleTapEvent(coordinator)])


class WhoopDoubleTapEvent(WhoopEntity, EventEntity):
    """Fires when the strap reports that it was tapped twice."""

    entity_description = DOUBLE_TAP

    def __init__(self, coordinator: WhoopCoordinator) -> None:
        """Initialize the event."""
        super().__init__(coordinator, DOUBLE_TAP.key)

    @property
    def available(self) -> bool:
        """Return True: an event entity has no current value that could go stale.

        If it came and went with every session, an automation that triggers
        on its state would run at each reconnect.
        """
        return True

    async def async_added_to_hass(self) -> None:
        """Start listening for double taps."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_double_tap_listener(self._async_double_tap)
        )

    @callback
    def _async_double_tap(self, when: dt.datetime) -> None:
        self._trigger_event(EVENT_DOUBLE_TAP, {"tapped_at": when.isoformat()})
        self.async_write_ha_state()

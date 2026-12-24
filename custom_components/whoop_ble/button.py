"""The wrist buzz of a WHOOP strap."""

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DEFAULT_BUZZ_PULSES
from .coordinator import WhoopConfigEntry, WhoopCoordinator
from .entity import WhoopEntity, async_remove_stale_entities

PARALLEL_UPDATES = 1

BUZZ = ButtonEntityDescription(key="buzz")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WhoopConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buzz button of a standalone strap."""
    coordinator = entry.runtime_data
    keys = [BUZZ.key] if coordinator.standalone else []
    async_remove_stale_entities(hass, coordinator, "button", keys)
    if keys:
        async_add_entities([WhoopBuzzButton(coordinator)])


class WhoopBuzzButton(WhoopEntity, ButtonEntity):
    """Buzzes the strap on the wrist."""

    entity_description = BUZZ

    def __init__(self, coordinator: WhoopCoordinator) -> None:
        """Initialize the button."""
        super().__init__(coordinator, BUZZ.key)

    async def async_press(self) -> None:
        """Buzz the strap."""
        await self.coordinator.async_buzz(DEFAULT_BUZZ_PULSES)

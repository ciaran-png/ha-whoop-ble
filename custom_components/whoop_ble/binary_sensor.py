"""Binary sensors of WHOOP straps."""

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import WhoopConfigEntry, WhoopCoordinator
from .entity import WhoopEntity, async_remove_stale_entities
from .models import WhoopState
from .protocol import DeviceKind

PARALLEL_UPDATES = 0


def _is_strap(coordinator: WhoopCoordinator) -> bool:
    return coordinator.kind is DeviceKind.STRAP


def _standalone(coordinator: WhoopCoordinator) -> bool:
    return coordinator.standalone


@dataclass(frozen=True, kw_only=True)
class WhoopBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a WHOOP binary sensor."""

    value_fn: Callable[[WhoopState], bool | None]
    exists_fn: Callable[[WhoopCoordinator], bool]
    # The connection sensor is the one entity that is always available.
    always_available: bool = False


BINARY_SENSORS: tuple[WhoopBinarySensorDescription, ...] = (
    WhoopBinarySensorDescription(
        key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.connected,
        exists_fn=_is_strap,
        always_available=True,
    ),
    WhoopBinarySensorDescription(
        key="worn",
        value_fn=lambda state: state.worn,
        exists_fn=_standalone,
    ),
    WhoopBinarySensorDescription(
        key="powerpack_attached",
        device_class=BinarySensorDeviceClass.PLUG,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.powerpack_attached,
        exists_fn=_standalone,
    ),
    WhoopBinarySensorDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.charging,
        exists_fn=_standalone,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WhoopConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors of a WHOOP strap."""
    coordinator = entry.runtime_data
    descriptions = [
        description
        for description in BINARY_SENSORS
        if description.exists_fn(coordinator)
    ]
    async_remove_stale_entities(
        hass,
        coordinator,
        "binary_sensor",
        (description.key for description in descriptions),
    )
    async_add_entities(
        WhoopBinarySensor(coordinator, description) for description in descriptions
    )


class WhoopBinarySensor(WhoopEntity, BinarySensorEntity):
    """A binary sensor of a WHOOP strap."""

    entity_description: WhoopBinarySensorDescription

    def __init__(
        self, coordinator: WhoopCoordinator, description: WhoopBinarySensorDescription
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return whether the binary sensor has something current to show."""
        return self.entity_description.always_available or super().available

    @property
    def is_on(self) -> bool | None:
        """Return the state of the binary sensor."""
        return self.entity_description.value_fn(self.coordinator.state)

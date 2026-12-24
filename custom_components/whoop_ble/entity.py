"""Base entity for WHOOP BLE."""

from collections.abc import Iterable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import WhoopCoordinator


@callback
def async_remove_stale_entities(
    hass: HomeAssistant,
    coordinator: WhoopCoordinator,
    domain: str,
    keys: Iterable[str],
) -> None:
    """Remove the entities of a platform that the device no longer has.

    Which entities a strap has depends on its mode and options. After a
    change, the ones that are gone would otherwise stay behind as unavailable.
    """
    registry = er.async_get(hass)
    wanted = {f"{coordinator.address}_{key}" for key in keys}
    for entity in er.async_entries_for_config_entry(
        registry, coordinator.config_entry.entry_id
    ):
        if entity.domain == domain and entity.unique_id not in wanted:
            registry.async_remove(entity.entity_id)


class WhoopEntity(CoordinatorEntity[WhoopCoordinator]):
    """An entity of one WHOOP device."""

    _attr_has_entity_name = True
    # Whether the entity only has a value while a session with the strap is
    # open. Otherwise it keeps its value while the device is in range.
    _needs_session = True
    # Whether the entity describes something that is over, and so has its
    # value whether or not the device is here.
    _always_available = False

    def __init__(self, coordinator: WhoopCoordinator, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        state = coordinator.state
        self._attr_unique_id = f"{coordinator.address}_{key}"
        self._attr_translation_key = key
        # Only what is known: a value left out keeps what an earlier session
        # read, where an empty one would wipe it.
        details: dict[str, str] = {}
        if model := coordinator.device_model():
            details["model"] = model
        if state.hardware_version:
            details["hw_version"] = state.hardware_version
        if state.firmware_version:
            details["sw_version"] = state.firmware_version
        if state.serial:
            details["serial_number"] = state.serial
        self._attr_device_info = DeviceInfo(
            connections={(dr.CONNECTION_BLUETOOTH, coordinator.address)},
            identifiers={(DOMAIN, coordinator.address)},
            name=state.name,
            manufacturer=MANUFACTURER,
            **details,
        )

    @property
    def available(self) -> bool:
        """Return whether the entity has something current to show."""
        if self._always_available:
            return True
        if self._needs_session:
            return self.coordinator.in_session
        return self.coordinator.in_range

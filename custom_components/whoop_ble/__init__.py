"""WHOOP BLE: local Bluetooth for WHOOP straps and the Wireless PowerPack.

A strap is set up in one of two modes. Broadcast mode reads the standard
heart rate and battery services next to the WHOOP app and writes nothing to
the strap. Standalone mode talks to the strap in place of the app.
"""

import probatio

from homeassistant.const import ATTR_DEVICE_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import ATTR_PULSES, DEFAULT_BUZZ_PULSES, DOMAIN, SERVICE_BUZZ
from .coordinator import (
    NIGHT_STORE_VERSION,
    SLEEP_STORE_VERSION,
    WhoopConfigEntry,
    WhoopCoordinator,
    night_store_key,
    sleep_store_key,
)
from .protocol import DeviceKind
from .protocol.const import MAX_BUZZ_PULSES

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.SENSOR,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

BUZZ_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_DEVICE_ID): cv.string,
        probatio.Optional(ATTR_PULSES, default=DEFAULT_BUZZ_PULSES): probatio.All(
            probatio.Coerce(int), probatio.Range(min=1, max=MAX_BUZZ_PULSES)
        ),
    }
)


def _coordinator_for_device(hass: HomeAssistant, device_id: str) -> WhoopCoordinator:
    device = dr.async_get(hass).async_get(device_id)
    entry = (
        hass.config_entries.async_get_entry(device.config_entry_id)
        if device is not None and device.config_entry_id is not None
        else None
    )
    if entry is not None and entry.domain == DOMAIN:
        coordinator = getattr(entry, "runtime_data", None)
        # A PowerPack is a WHOOP device too, but there is nothing to buzz.
        if (
            isinstance(coordinator, WhoopCoordinator)
            and coordinator.kind is DeviceKind.STRAP
        ):
            return coordinator
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="device_not_found"
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's action."""

    async def _async_buzz(call: ServiceCall) -> None:
        coordinator = _coordinator_for_device(hass, call.data[ATTR_DEVICE_ID])
        await coordinator.async_buzz(call.data[ATTR_PULSES])

    hass.services.async_register(DOMAIN, SERVICE_BUZZ, _async_buzz, schema=BUZZ_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WhoopConfigEntry) -> bool:
    """Set up a WHOOP device from a config entry."""
    coordinator = WhoopCoordinator(hass, entry)
    await coordinator.async_load()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Only once every platform has subscribed: the session starts at once.
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WhoopConfigEntry) -> bool:
    """Unload a config entry."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: WhoopConfigEntry) -> None:
    """Forget what was kept of a device that is removed."""
    for version, key in (
        (SLEEP_STORE_VERSION, sleep_store_key(entry.entry_id)),
        (NIGHT_STORE_VERSION, night_store_key(entry.entry_id)),
    ):
        await Store[dict](hass, version, key).async_remove()

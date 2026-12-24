"""Diagnostics support for WHOOP BLE."""

from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_SERIAL_TAIL, DOMAIN
from .coordinator import WhoopConfigEntry, WhoopCoordinator

# The Bluetooth address and the serial number identify one device. The name
# and the entry title carry the end of the serial number. The source of an
# advertisement is the address of the adapter or proxy that received it.
TO_REDACT = {
    "address",
    "source",
    "discovery_keys",
    "unique_id",
    "title",
    "name",
    "serial",
    CONF_SERIAL_TAIL,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: WhoopConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    service_info = bluetooth.async_last_service_info(
        hass, coordinator.address, connectable=True
    )
    advertisement: dict[str, Any] | None = None
    if service_info is not None:
        advertisement = {
            "rssi": service_info.rssi,
            "source": service_info.source,
            "connectable": service_info.connectable,
            "service_uuids": list(service_info.service_uuids),
            # Which kinds of data ride along, not the data: of a model nobody
            # has looked at, that is what tells how to recognise it.
            "manufacturer_ids": sorted(service_info.manufacturer_data),
            "service_data_uuids": sorted(service_info.service_data),
            # Whether a name is advertised; the name itself ends in the
            # serial number.
            "has_name": bool(service_info.name),
        }
    # A strap names the PowerPack it is attached to, and that PowerPack may be
    # another device here: what identifies any of them is hidden in the raw
    # packets of each.
    others: list[bytes] = []
    for other in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(other, "runtime_data", None)
        if other.entry_id != entry.entry_id and isinstance(runtime, WhoopCoordinator):
            others.extend(runtime.secrets)
    return async_redact_data(
        {
            "entry": entry.as_dict(),
            "device": coordinator.diagnostics(others),
            "advertisement": advertisement,
        },
        TO_REDACT,
    )

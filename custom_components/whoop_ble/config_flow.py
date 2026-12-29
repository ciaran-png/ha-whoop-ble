"""Config flow for WHOOP BLE.

A strap advertises its name to every Bluetooth receiver in range, so Home
Assistant also finds the straps of neighbors and guests. The flow therefore
shows how strongly and by which scanner a device is heard, and names it by
the end of its serial number.

A strap is set up in one of two modes. Broadcast mode only reads the standard
heart rate and battery services, next to the WHOOP app. Standalone mode talks
to the strap in place of the app, and asks one more question: whether the
records the strap has stored are left alone or read and cleared. It is not
offered for a WHOOP 4.0, on which its commands have not been tested.
"""

from typing import Any, override

import probatio

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowContext,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_GENERATION,
    CONF_KIND,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_SERIAL_TAIL,
    CONF_STORED_RECORDS,
    DEFAULT_LIVE_HEART_RATE,
    DEFAULT_MODE,
    DEFAULT_STORED_RECORDS,
    DOMAIN,
    Mode,
    StoredRecords,
    device_title,
)
from .protocol import Classification, DeviceKind, Generation, classify

# Whether this Home Assistant release lets a flow mark itself as one that only
# asks for a confirmation.
MARKS_CONFIRM_ONLY = "confirm_only" in ConfigFlowContext.__optional_keys__

MODE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[mode.value for mode in Mode],
        translation_key="mode",
        mode=SelectSelectorMode.LIST,
    )
)
STORED_RECORDS_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[choice.value for choice in StoredRecords],
        translation_key="stored_records",
        mode=SelectSelectorMode.LIST,
    )
)


def classify_service_info(
    service_info: BluetoothServiceInfoBleak,
) -> Classification | None:
    """Return what kind of WHOOP device an advertisement comes from, if any."""
    return classify(service_info.name, service_info.service_uuids)


def _mode_schema(default: Mode) -> probatio.Schema:
    return probatio.Schema(
        {probatio.Required(CONF_MODE, default=default.value): MODE_SELECTOR}
    )


def _standalone_schema(
    stored_records: StoredRecords | None, live_heart_rate: bool
) -> probatio.Schema:
    # Leaving the records alone is the default: reading them makes the strap
    # discard them, which has to be a choice the user makes.
    chosen = stored_records or DEFAULT_STORED_RECORDS
    return probatio.Schema(
        {
            probatio.Required(
                CONF_STORED_RECORDS, default=chosen.value
            ): STORED_RECORDS_SELECTOR,
            probatio.Required(
                CONF_LIVE_HEART_RATE, default=live_heart_rate
            ): BooleanSelector(),
        }
    )


class WhoopBleConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for WHOOP BLE."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._address: str | None = None
        self._classification: Classification | None = None
        self._discovered: dict[str, tuple[Classification, int]] = {}
        self._options: dict[str, Any] = {}

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> WhoopBleOptionsFlow:
        """Return the options flow."""
        return WhoopBleOptionsFlow()

    @classmethod
    @callback
    @override
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        """Return whether the entry has options: a strap has, a PowerPack has none."""
        return config_entry.data.get(CONF_KIND) == DeviceKind.STRAP

    @property
    def _title(self) -> str:
        assert self._classification is not None
        return device_title(
            self._classification.kind is DeviceKind.POWERPACK,
            self._classification.serial_tail,
        )

    @property
    def _broadcast_only(self) -> bool:
        """Return whether the strap is one that standalone mode is not for."""
        assert self._classification is not None
        return self._classification.generation is Generation.GEN4

    @callback
    def _async_refresh(self) -> None:
        """Take what the device has advertised since it was found.

        A device does not put its name and its service in every
        advertisement, and Home Assistant reports a new device with the first
        one it hears. What is already known is kept.
        """
        assert self._address is not None
        assert self._classification is not None
        known = self._classification
        if known.serial is not None and (
            known.generation is not None or known.kind is DeviceKind.POWERPACK
        ):
            return
        info = bluetooth.async_last_service_info(
            self.hass, self._address, connectable=True
        )
        if info is None:
            return
        latest = classify_service_info(info)
        if latest is None or latest.kind is not known.kind:
            return
        merged = Classification(
            known.kind,
            known.generation or latest.generation,
            known.serial or latest.serial,
        )
        if merged == known:
            return
        self._classification = merged
        if merged.serial != known.serial:
            self.async_update_title_placeholders({"name": self._title})

    def _placeholders(self) -> dict[str, str]:
        """Return what the steps show: the name and how the device is received."""
        assert self._address is not None
        self._async_refresh()
        rssi, scanner_name = "?", "?"
        if info := bluetooth.async_last_service_info(
            self.hass, self._address, connectable=True
        ):
            rssi, scanner_name = str(info.rssi), info.source
            if scanner := bluetooth.async_scanner_by_source(self.hass, info.source):
                scanner_name = scanner.name
        return {
            "name": self._title,
            "address": self._address,
            "rssi": rssi,
            "scanner": scanner_name,
        }

    @override
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a device discovered through Bluetooth."""
        classification = classify_service_info(discovery_info)
        if classification is None:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._classification = classification
        self.context["title_placeholders"] = {"name": self._title}
        return await self._async_step_device()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick one of the WHOOP devices in range."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._address = address
            self._classification = self._discovered[address][0]
            self.context["title_placeholders"] = {"name": self._title}
            return await self._async_step_device()

        configured = self._async_current_ids(include_ignore=False)
        for service_info in bluetooth.async_discovered_service_info(
            self.hass, connectable=True
        ):
            if service_info.address in configured:
                continue
            if classification := classify_service_info(service_info):
                self._discovered[service_info.address] = (
                    classification,
                    service_info.rssi,
                )
        if not self._discovered:
            return self.async_abort(reason="no_devices_found")
        # Strongest signal first: the user's own device is normally the closest.
        choices = {
            address: (
                f"{device_title(found.kind is DeviceKind.POWERPACK, found.serial_tail)}"
                f" ({rssi} dBm, {address})"
            )
            for address, (found, rssi) in sorted(
                self._discovered.items(), key=lambda item: item[1][1], reverse=True
            )
        }
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_ADDRESS): probatio.In(choices)}
            ),
        )

    async def _async_step_device(self) -> ConfigFlowResult:
        assert self._classification is not None
        if self._classification.kind is DeviceKind.POWERPACK:
            return await self.async_step_powerpack()
        return await self.async_step_strap()

    async def async_step_powerpack(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a PowerPack."""
        if user_input is not None:
            return self._async_create()
        if MARKS_CONFIRM_ONLY:
            self._set_confirm_only()
        return self.async_show_form(
            step_id="powerpack", description_placeholders=self._placeholders()
        )

    async def async_step_strap(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how Home Assistant talks to the strap."""
        # A later advertisement may have told the generation.
        placeholders = self._placeholders()
        if self._broadcast_only and (
            user_input is None or user_input[CONF_MODE] == Mode.STANDALONE
        ):
            return await self.async_step_broadcast_only()
        if user_input is not None:
            self._options = {CONF_MODE: user_input[CONF_MODE]}
            if user_input[CONF_MODE] == Mode.STANDALONE:
                return await self.async_step_standalone()
            return self._async_create()
        # A choice, not a confirmation, even if the flow was marked as one.
        self.context.pop("confirm_only", None)
        return self.async_show_form(
            step_id="strap",
            data_schema=_mode_schema(DEFAULT_MODE),
            description_placeholders=placeholders,
        )

    async def async_step_broadcast_only(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a strap that is only used next to the WHOOP app."""
        if user_input is not None:
            return self._async_create()
        if MARKS_CONFIRM_ONLY:
            self._set_confirm_only()
        return self.async_show_form(
            step_id="broadcast_only", description_placeholders=self._placeholders()
        )

    async def async_step_standalone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose what a standalone strap's stored records are used for."""
        # A later advertisement may have told the generation since the last
        # step, or while this form was open.
        placeholders = self._placeholders()
        if self._broadcast_only:
            return await self.async_step_broadcast_only()
        if user_input is not None:
            self._options.update(user_input)
            return self._async_create()
        return self.async_show_form(
            step_id="standalone",
            data_schema=_standalone_schema(None, DEFAULT_LIVE_HEART_RATE),
            description_placeholders=placeholders,
        )

    @callback
    def _async_create(self) -> ConfigFlowResult:
        assert self._classification is not None
        # Another flow may have added the device since this one last looked.
        self._abort_if_unique_id_configured()
        self._async_refresh()
        found = self._classification
        if self._broadcast_only:
            # Whatever an earlier form asked.
            self._options = {CONF_MODE: Mode.BROADCAST.value}
        return self.async_create_entry(
            title=self._title,
            data={
                CONF_KIND: found.kind.value,
                CONF_GENERATION: int(found.generation) if found.generation else None,
                CONF_SERIAL_TAIL: found.serial_tail,
            },
            options=self._options,
        )


class WhoopBleOptionsFlow(OptionsFlowWithReload):
    """Change how Home Assistant talks to a strap."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        self._options: dict[str, Any] = {}

    @property
    def _broadcast_only(self) -> bool:
        """Return whether the strap is one that standalone mode is not for.

        A session can tell the generation while the form is open.
        """
        return self.config_entry.data.get(CONF_GENERATION) == Generation.GEN4

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the mode."""
        if self.config_entry.data.get(CONF_KIND) != DeviceKind.STRAP:
            return self.async_abort(reason="no_options")
        if self._broadcast_only:
            return await self.async_step_broadcast_only()
        if user_input is not None:
            self._options = {CONF_MODE: user_input[CONF_MODE]}
            if user_input[CONF_MODE] == Mode.STANDALONE:
                return await self.async_step_standalone()
            return self.async_create_entry(data=self._options)
        current = Mode(self.config_entry.options.get(CONF_MODE, DEFAULT_MODE))
        return self.async_show_form(step_id="init", data_schema=_mode_schema(current))

    async def async_step_broadcast_only(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Say that there is one mode for this strap, and save it."""
        if user_input is not None:
            return self.async_create_entry(data={CONF_MODE: Mode.BROADCAST.value})
        return self.async_show_form(step_id="broadcast_only")

    async def async_step_standalone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose what a standalone strap's stored records are used for."""
        if self._broadcast_only:
            return await self.async_step_broadcast_only()
        if user_input is not None:
            self._options.update(user_input)
            return self.async_create_entry(data=self._options)
        options = self.config_entry.options
        stored = options.get(CONF_STORED_RECORDS)
        return self.async_show_form(
            step_id="standalone",
            data_schema=_standalone_schema(
                StoredRecords(stored) if stored else None,
                options.get(CONF_LIVE_HEART_RATE, DEFAULT_LIVE_HEART_RATE),
            ),
        )

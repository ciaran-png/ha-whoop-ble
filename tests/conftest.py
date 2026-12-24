"""Fixtures for the WHOOP BLE tests."""

from collections.abc import Generator
from unittest.mock import patch

import pytest

# Imported before the ``hass`` fixture runs. With the helper package for the
# oldest supported release, Home Assistant's loader puts that package's own
# ``testing_config`` first on ``sys.path`` and imports ``custom_components``:
# unless ours is already in ``sys.modules``, the package's empty one wins and
# the integration is "not found".
import custom_components  # noqa: F401
from custom_components.whoop_ble.const import DOMAIN

from .sim import SimNetwork

# The logger Home Assistant reports an integration's use of its API with.
USAGE_REPORT_LOGGER = "homeassistant.helpers.frame"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Make ``custom_components/`` loadable in every test."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth(
    auto_enable_custom_integrations: None, enable_bluetooth: None
) -> None:
    """Set up a mocked Bluetooth integration (real manager, no real scanner).

    Depends on ``auto_enable_custom_integrations`` so the Bluetooth manager
    indexes this integration's manifest matchers when it starts.
    """


@pytest.fixture(autouse=True)
def fail_on_usage_report(caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Fail a test in which Home Assistant reports how the integration uses it.

    Home Assistant logs such a report when an integration uses something that
    is deprecated, some releases before that stops working.
    """
    yield
    reports = [
        record.getMessage()
        for when in ("setup", "call")
        for record in caplog.get_records(when)
        if record.name == USAGE_REPORT_LOGGER and DOMAIN in record.getMessage()
    ]
    assert not reports


@pytest.fixture(autouse=True)
def auto_mock_storage(hass_storage: dict[str, object]) -> None:
    """Keep what Home Assistant stores in memory, not in a folder of the tests."""


@pytest.fixture
def network() -> Generator[SimNetwork]:
    """Replace the Bluetooth connection with simulated devices.

    A test adds the devices that exist. Connecting to an address that has no
    device fails, as it does for a device that is out of reach.
    """
    simulated = SimNetwork()
    with (
        patch(
            "custom_components.whoop_ble.coordinator.establish_connection",
            simulated.establish_connection,
        ),
        # No waiting between connection attempts or reads of stored records.
        patch("custom_components.whoop_ble.coordinator.RECONNECT_MIN", 0.01),
        patch("custom_components.whoop_ble.coordinator.RECONNECT_MAX", 0.05),
        patch("custom_components.whoop_ble.coordinator.BROADCAST_OFF_RETRY", 0.05),
        patch("custom_components.whoop_ble.coordinator.POWERPACK_RETRY_MIN", 0.01),
        # A batch that came up short is asked for again after a moment.
        patch("custom_components.whoop_ble.coordinator.HISTORY_REPEAT_QUIET", 0.06),
        patch("custom_components.whoop_ble.coordinator.HISTORY_MARKER_WAIT", 0.02),
    ):
        yield simulated
        # A strap that was still repeating the end of a batch stops.
        for device in simulated.devices.values():
            stop = getattr(device, "stop_repeating", None)
            if stop is not None:
                stop()

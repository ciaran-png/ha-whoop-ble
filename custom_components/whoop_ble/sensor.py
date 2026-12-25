"""Sensors of WHOOP straps and the Wireless PowerPack."""

from collections.abc import Callable
from dataclasses import dataclass
import datetime as dt
import math

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    STATE_UNKNOWN,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import FLOAT_PRECISION
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .backfill import RECORD_KEYS, PastValue
from .coordinator import WhoopConfigEntry, WhoopCoordinator
from .entity import WhoopEntity, async_remove_stale_entities
from .models import WhoopState
from .protocol import DeviceKind, Generation
from .protocol.const import ACTIVITY_LABELS, REST_STATE_LABELS
from .sleep import AWAKE, DEEP, LIGHT, REM, STAGES, SleepSummary

PARALLEL_UPDATES = 0

type SensorValue = float | int | str | dt.datetime | None

# In place of a past value: the sensor shows what the strap says now.
_NOW: object = object()


def _is_strap(coordinator: WhoopCoordinator) -> bool:
    return coordinator.kind is DeviceKind.STRAP


def _always(coordinator: WhoopCoordinator) -> bool:
    return True


def _standalone(coordinator: WhoopCoordinator) -> bool:
    return coordinator.standalone


def _stored_records(coordinator: WhoopCoordinator) -> bool:
    return coordinator.reads_stored_records


def _dated(coordinator: WhoopCoordinator) -> bool:
    return coordinator.kind is DeviceKind.POWERPACK or coordinator.reads_stored_records


@dataclass(frozen=True, kw_only=True)
class WhoopSensorDescription(SensorEntityDescription):
    """Describes a WHOOP sensor."""

    value_fn: Callable[[WhoopState], SensorValue]
    # Whether the device has this sensor, given how it is set up.
    exists_fn: Callable[[WhoopCoordinator], bool] = _always
    # Whether the value only holds while a session with the strap is open.
    needs_session: bool = True
    # Whether the value describes something that is over, and so stays while
    # the strap is away.
    always_available: bool = False


def _night[T](
    value_fn: Callable[[SleepSummary], T],
) -> Callable[[WhoopState], T | None]:
    """Return a value of the last sleep that ended, once there is one."""

    def value(state: WhoopState) -> T | None:
        return value_fn(state.last_sleep) if state.last_sleep is not None else None

    return value


def _night_sensor(
    key: str, value_fn: Callable[[SleepSummary], SensorValue], **kwargs: object
) -> WhoopSensorDescription:
    """Describe a sensor of the last sleep, as estimated from the records."""
    return WhoopSensorDescription(
        key=key,
        value_fn=_night(value_fn),
        exists_fn=_stored_records,
        needs_session=False,
        always_available=True,
        **kwargs,  # type: ignore[arg-type]
    )


def _minutes(key: str, stage: str | None = None) -> WhoopSensorDescription:
    """Describe a length of time of the last sleep: all of it, or one stage."""
    return _night_sensor(
        key,
        lambda night: round(
            night.sleep_minutes if stage is None else night.minutes[stage]
        ),
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
    )


SENSORS: tuple[WhoopSensorDescription, ...] = (
    WhoopSensorDescription(
        key="heart_rate",
        native_unit_of_measurement="bpm",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda state: state.heart_rate,
        exists_fn=_is_strap,
    ),
    WhoopSensorDescription(
        key="hrv",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda state: state.hrv_rmssd,
        exists_fn=_is_strap,
    ),
    WhoopSensorDescription(
        key="rr_interval",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.rr_interval,
        exists_fn=_is_strap,
    ),
    WhoopSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.battery,
        needs_session=False,
    ),
    WhoopSensorDescription(
        key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=3,
        value_fn=lambda state: state.battery_voltage,
        exists_fn=_standalone,
        needs_session=False,
    ),
    WhoopSensorDescription(
        key="skin_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda state: state.skin_temperature,
        exists_fn=_stored_records,
    ),
    WhoopSensorDescription(
        key="steps",
        native_unit_of_measurement="steps",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda state: state.steps,
        exists_fn=_stored_records,
    ),
    WhoopSensorDescription(
        key="activity",
        device_class=SensorDeviceClass.ENUM,
        options=list(ACTIVITY_LABELS.values()),
        value_fn=lambda state: state.activity,
        exists_fn=_stored_records,
    ),
    WhoopSensorDescription(
        key="movement",
        native_unit_of_measurement="g",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.movement,
        exists_fn=_stored_records,
    ),
    WhoopSensorDescription(
        key="rest_state",
        device_class=SensorDeviceClass.ENUM,
        options=list(REST_STATE_LABELS.values()),
        value_fn=lambda state: state.rest_state,
        exists_fn=_stored_records,
    ),
    WhoopSensorDescription(
        key="blood_oxygen",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda state: state.blood_oxygen,
        exists_fn=_stored_records,
    ),
    # Estimated here from the stored records: see sleep.py.
    WhoopSensorDescription(
        key="sleep_stage",
        device_class=SensorDeviceClass.ENUM,
        options=list(STAGES),
        value_fn=lambda state: state.sleep_stage,
        exists_fn=_stored_records,
    ),
    _night_sensor(
        "sleep_start",
        lambda night: dt_util.utc_from_timestamp(night.start),
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    _night_sensor(
        "sleep_end",
        lambda night: dt_util.utc_from_timestamp(night.end),
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    _minutes("sleep_duration"),
    _minutes("sleep_awake", AWAKE),
    _minutes("sleep_light", LIGHT),
    _minutes("sleep_deep", DEEP),
    _minutes("sleep_rem", REM),
    _night_sensor(
        "sleep_time_in_bed",
        lambda night: round(night.time_in_bed_minutes),
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _night_sensor(
        "sleep_restorative",
        lambda night: round(night.restorative_minutes),
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _night_sensor(
        "sleep_efficiency",
        lambda night: night.efficiency,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    _night_sensor(
        "sleep_wake_events",
        lambda night: night.wake_events,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _night_sensor(
        "resting_heart_rate",
        # A whole number, rounded down, as the WHOOP app's appears to be.
        lambda night: (
            None
            if night.resting_heart_rate is None
            else math.floor(night.resting_heart_rate)
        ),
        native_unit_of_measurement="bpm",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    _night_sensor(
        "sleep_hrv",
        lambda night: night.hrv_rmssd_ms,
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    _night_sensor(
        "respiratory_rate",
        lambda night: night.respiratory_rate,
        native_unit_of_measurement="breaths/min",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    _night_sensor(
        "sleep_blood_oxygen",
        lambda night: night.blood_oxygen,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    _night_sensor(
        "sleep_skin_temperature",
        lambda night: night.skin_temperature,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    WhoopSensorDescription(
        key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda state: state.last_sync,
        exists_fn=_dated,
        needs_session=False,
    ),
    WhoopSensorDescription(
        key="rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.rssi,
        needs_session=False,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: WhoopConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of a WHOOP device."""
    coordinator = entry.runtime_data
    descriptions = [
        description for description in SENSORS if description.exists_fn(coordinator)
    ]
    async_remove_stale_entities(
        hass, coordinator, "sensor", (description.key for description in descriptions)
    )
    async_add_entities(
        WhoopSensor(coordinator, description) for description in descriptions
    )


class WhoopSensor(WhoopEntity, SensorEntity):
    """A sensor of a WHOOP device."""

    entity_description: WhoopSensorDescription

    def __init__(
        self, coordinator: WhoopCoordinator, description: WhoopSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._needs_session = description.needs_session
        self._always_available = description.always_available
        if description.key == "battery":
            # A generation 5 strap reports tenths of a percent to a session
            # in standalone mode. Everything else reports whole percent.
            tenths = (
                coordinator.standalone
                and coordinator.state.generation is not Generation.GEN4
            )
            self._attr_suggested_display_precision = 1 if tenths else 0
        self._past: object = _NOW

    async def async_added_to_hass(self) -> None:
        """Have the history of the sensor filled from the stored records."""
        await super().async_added_to_hass()
        backfill = self.coordinator.backfill
        key = self.entity_description.key
        if backfill is not None and key in RECORD_KEYS:
            self.async_on_remove(backfill.async_add_sink(key, self))

    @property
    def native_value(self) -> SensorValue:
        """Return the value of the sensor."""
        if self._past is not _NOW:
            return self._past  # type: ignore[return-value]
        return self.entity_description.value_fn(self.coordinator.state)

    def past_state(self, value: PastValue) -> str | None:
        """Return the state the sensor would have with a value from the past.

        Home Assistant works it out as it does for the value of now, in the
        unit the sensor is set to, so that a past state reads like the ones
        next to it.
        """
        self._past = value
        try:
            state = self.state
        except ValueError:
            # Not a value this sensor can have, as a label it does not list.
            return None
        finally:
            self._past = _NOW
        if state is None:
            return STATE_UNKNOWN
        if isinstance(state, float):
            return f"{state:.{FLOAT_PRECISION}}"
        return str(state)

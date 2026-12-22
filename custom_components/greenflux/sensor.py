"""Sensors for GreenFlux chargers and sockets."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    Platform,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import GreenFluxConfigEntry
from .const import (
    CONF_CHARGER_ID,
    CONF_PLATFORM_NUMBER,
    DOMAIN,
    POWER_MAX_AGE,
    STATUS_OPTIONS,
    SUBENTRY_TYPE_CHARGER,
)
from .entity import GreenFluxSocketEntity
from .models import CHARGING_STATES, GreenFluxSocket, GreenFluxStation
from .naming import charger_prefix, socket_prefix


@dataclass(frozen=True, kw_only=True)
class GreenFluxSensorDescription(SensorEntityDescription):
    """Describe a GreenFlux socket sensor."""

    value_fn: Callable[[GreenFluxStation, GreenFluxSocket, GreenFluxSocketEntity], Any]


def _station_value(
    field: str,
) -> Callable[[GreenFluxStation, GreenFluxSocket, GreenFluxSocketEntity], Any]:
    return lambda station, socket, entity: getattr(station, field)


def _socket_value(
    field: str,
) -> Callable[[GreenFluxStation, GreenFluxSocket, GreenFluxSocketEntity], Any]:
    return lambda station, socket, entity: getattr(socket, field)


SENSORS: tuple[GreenFluxSensorDescription, ...] = (
    GreenFluxSensorDescription(
        key="tag_id",
        translation_key="tag_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station, socket, entity: entity.runtime_state.tag_id,
    ),
    GreenFluxSensorDescription(
        key="current_power",
        translation_key="current_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.power(
            datetime.now(timezone.utc), POWER_MAX_AGE
        ),
    ),
    GreenFluxSensorDescription(
        key="energy",
        translation_key="energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
        value_fn=lambda station, socket, entity: entity.runtime_state.energy_kwh,
    ),
    GreenFluxSensorDescription(
        key="manufacturer",
        translation_key="manufacturer",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_station_value("manufacturer"),
    ),
    GreenFluxSensorDescription(
        key="model",
        translation_key="model",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_station_value("model"),
    ),
    GreenFluxSensorDescription(
        key="serial_number",
        translation_key="serial_number",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_station_value("serial_number"),
    ),
    GreenFluxSensorDescription(
        key="firmware_version",
        translation_key="firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_station_value("firmware_version"),
    ),
    GreenFluxSensorDescription(
        key="ip_address",
        translation_key="ip_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_station_value("ip_address"),
    ),
    GreenFluxSensorDescription(
        key="charging_state",
        translation_key="charging_state",
        device_class=SensorDeviceClass.ENUM,
        options=sorted({*CHARGING_STATES.values(), "unknown"}),
        value_fn=lambda station, socket, entity: entity.runtime_state.charging_state,
    ),
    GreenFluxSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        value_fn=lambda station, socket, entity: (
            entity.runtime_state.live_status or socket.status
        ),
    ),
    GreenFluxSensorDescription(
        key="power_type",
        translation_key="power_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_socket_value("power_type"),
    ),
    GreenFluxSensorDescription(
        key="voltage",
        translation_key="voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        value_fn=_socket_value("voltage"),
    ),
    GreenFluxSensorDescription(
        key="amperage",
        translation_key="amperage",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        value_fn=_socket_value("amperage"),
    ),
    GreenFluxSensorDescription(
        key="max_power",
        translation_key="max_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        value_fn=_socket_value("max_power"),
    ),
    GreenFluxSensorDescription(
        key="next_scheduled_status",
        name="Next scheduled status",
        translation_key="next_scheduled_status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_socket_value("next_scheduled_status"),
    ),
    GreenFluxSensorDescription(
        key="next_scheduled_start",
        name="Next scheduled start",
        translation_key="next_scheduled_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_socket_value("next_scheduled_start"),
    ),
    GreenFluxSensorDescription(
        key="next_scheduled_end",
        name="Next scheduled end",
        translation_key="next_scheduled_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_socket_value("next_scheduled_end"),
    ),
    GreenFluxSensorDescription(
        key="next_scheduled_message",
        name="Next scheduled message",
        translation_key="next_scheduled_message",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_socket_value("next_scheduled_message"),
    ),
    GreenFluxSensorDescription(
        key="session_id",
        translation_key="session_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station, socket, entity: entity.runtime_state.session_id,
    ),
    GreenFluxSensorDescription(
        key="transaction_id",
        translation_key="transaction_id",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station, socket, entity: entity.runtime_state.transaction_id,
    ),
    GreenFluxSensorDescription(
        key="battery",
        translation_key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.reported_soc,
    ),
    GreenFluxSensorDescription(
        key="live_power_offered",
        translation_key="live_power_offered",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("poweroffered"),
    ),
    GreenFluxSensorDescription(
        key="live_current",
        translation_key="live_current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("currentimport"),
    ),
    GreenFluxSensorDescription(
        key="live_current_offered",
        translation_key="live_current_offered",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("currentoffered"),
    ),
    GreenFluxSensorDescription(
        key="live_voltage",
        translation_key="live_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("voltage"),
    ),
    GreenFluxSensorDescription(
        key="temperature",
        translation_key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("temperature"),
    ),
    GreenFluxSensorDescription(
        key="frequency",
        translation_key="frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("frequency"),
    ),
    GreenFluxSensorDescription(
        key="power_factor",
        translation_key="power_factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda station, socket, entity: entity.runtime_state.meter.aggregate("powerfactor"),
    ),
)


@dataclass(frozen=True, kw_only=True)
class GreenFluxChargerSensorDescription(SensorEntityDescription):
    """Describe a charger-level GreenFlux sensor."""

    value_fn: Callable[[GreenFluxStation], Any]


CHARGER_SENSORS: tuple[GreenFluxChargerSensorDescription, ...] = (
    GreenFluxChargerSensorDescription(
        key="meter_value_sample_interval",
        translation_key="meter_value_sample_interval",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.meter_sample_interval,
    ),
    GreenFluxChargerSensorDescription(
        key="meter_values_sampled_data",
        translation_key="meter_values_sampled_data",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.meter_sampled_data,
    ),
    GreenFluxChargerSensorDescription(
        key="maintenance_info",
        name="Maintenance info",
        translation_key="maintenance_info",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.maintenance_info,
    ),
    GreenFluxChargerSensorDescription(
        key="next_scheduled_status",
        name="Next scheduled status",
        translation_key="next_scheduled_status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.next_scheduled_status,
    ),
    GreenFluxChargerSensorDescription(
        key="next_scheduled_start",
        name="Next scheduled start",
        translation_key="next_scheduled_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.next_scheduled_start,
    ),
    GreenFluxChargerSensorDescription(
        key="next_scheduled_end",
        name="Next scheduled end",
        translation_key="next_scheduled_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.next_scheduled_end,
    ),
    GreenFluxChargerSensorDescription(
        key="next_scheduled_message",
        name="Next scheduled message",
        translation_key="next_scheduled_message",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda station: station.next_scheduled_message,
    ),
)


_AUTO_ENABLE_SENSORS: dict[str, str] = {
    "poweractiveimport": "current_power",
    "soc": "battery",
    "poweroffered": "live_power_offered",
    "currentimport": "live_current",
    "currentoffered": "live_current_offered",
    "voltage": "live_voltage",
    "temperature": "temperature",
    "frequency": "frequency",
    "powerfactor": "power_factor",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GreenFluxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up GreenFlux sensor entities and discover new sockets on refresh."""
    known: set[tuple[str, str]] = set()
    checked_auto_enable: set[str] = set()
    entity_registry = er.async_get(hass)
    platform_number = int(entry.data.get(CONF_PLATFORM_NUMBER, 1))

    @callback
    def async_enable_reported_sensors() -> None:
        stations = entry.runtime_data.station_coordinator.data or {}
        states = (
            entry.runtime_data.notification_coordinator.data.states
            if entry.runtime_data.notification_coordinator.data
            else {}
        )
        for (charger_id, socket_key), state in states.items():
            station = stations.get(charger_id)
            if station is None:
                continue
            socket = next((item for item in station.sockets if item.key == socket_key), None)
            if socket is None:
                continue
            prefix = socket_prefix(platform_number, charger_id, socket.ordinal)
            for measurand, sensor_key in _AUTO_ENABLE_SENSORS.items():
                has_data = measurand in state.meter.samples or (
                    measurand == "soc" and state.reported_soc is not None
                )
                if not has_data:
                    continue
                unique_id = f"{prefix}_{sensor_key}"
                if unique_id in checked_auto_enable:
                    continue
                entity_id = entity_registry.async_get_entity_id(
                    Platform.SENSOR, DOMAIN, unique_id
                )
                if entity_id is None:
                    continue
                checked_auto_enable.add(unique_id)
                entity_entry = entity_registry.async_get(entity_id)
                if (
                    entity_entry is not None
                    and entity_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
                ):
                    entity_registry.async_update_entity(entity_id, disabled_by=None)

    @callback
    def async_add_new_entities() -> None:
        for subentry_id, subentry in entry.subentries.items():
            if subentry.subentry_type != SUBENTRY_TYPE_CHARGER:
                continue
            charger_id = str(subentry.data[CONF_CHARGER_ID])
            station = (entry.runtime_data.station_coordinator.data or {}).get(charger_id)
            parent_device_id = entry.runtime_data.charger_device_ids.get(charger_id)
            if station is None or parent_device_id is None:
                continue

            entities: list[SensorEntity] = []
            charger_identity = (charger_id, "__charger__")
            if charger_identity not in known:
                known.add(charger_identity)
                entities.extend(
                    GreenFluxChargerSensor(entry, charger_id, description)
                    for description in CHARGER_SENSORS
                )

            for socket in station.sockets:
                identity = (charger_id, socket.key)
                if identity in known:
                    continue
                known.add(identity)
                entities.extend(
                    GreenFluxSocketSensor(
                        entry,
                        charger_id,
                        socket,
                        parent_device_id,
                        description,
                    )
                    for description in SENSORS
                )
            if entities:
                async_add_entities(entities, config_subentry_id=subentry_id)

    async_add_new_entities()
    async_enable_reported_sensors()
    entry.async_on_unload(
        entry.runtime_data.station_coordinator.async_add_listener(
            async_add_new_entities
        )
    )
    entry.async_on_unload(
        entry.runtime_data.notification_coordinator.async_add_listener(
            async_enable_reported_sensors
        )
    )
    entry.async_on_unload(
        entry.runtime_data.meter_coordinator.async_add_listener(
            async_enable_reported_sensors
        )
    )


class GreenFluxSocketSensor(GreenFluxSocketEntity, SensorEntity):
    """A sensor belonging to one GreenFlux socket."""

    entity_description: GreenFluxSensorDescription

    def __init__(
        self,
        entry: GreenFluxConfigEntry,
        charger_id: str,
        socket: GreenFluxSocket,
        parent_device_id: str,
        description: GreenFluxSensorDescription,
    ) -> None:
        super().__init__(entry, charger_id, socket, parent_device_id)
        self.entity_description = description
        object_id = f"{self.object_id_prefix}_{description.key}"
        self._attr_unique_id = object_id
        self.entity_id = f"sensor.{object_id}"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the measurement time on the live power sensor."""
        if self.entity_description.key == "energy":
            sample = self.runtime_state.meter.samples.get("energyactiveimportregister")
            return {"meter_updated_at": sample[0].isoformat() if sample else None}
        if self.entity_description.key != "current_power":
            return None
        timestamp = self.runtime_state.power_updated_at
        meter = self.runtime_state.meter
        now = datetime.now(timezone.utc)
        measurements = {}
        for name, (sample_time, values) in meter.samples.items():
            if now - sample_time <= POWER_MAX_AGE:
                measurements[name] = {
                    "updated_at": sample_time.isoformat(),
                    "values": {phase or "total": value for phase, value in values.items()},
                }
        return {
            "meter_updated_at": timestamp.isoformat() if timestamp else None,
            "meter_measurements": measurements,
        }

    @property
    def native_value(self) -> Any:
        """Return the current sensor value."""
        station = (self.coordinator.data or {}).get(self.charger_id)
        socket = self.socket
        if station is None or socket is None:
            return None
        return self.entity_description.value_fn(station, socket, self)


class GreenFluxChargerSensor(CoordinatorEntity, SensorEntity):
    """A sensor attached directly to a GreenFlux charger device."""

    _attr_has_entity_name = True
    entity_description: GreenFluxChargerSensorDescription

    def __init__(
        self,
        entry: GreenFluxConfigEntry,
        charger_id: str,
        description: GreenFluxChargerSensorDescription,
    ) -> None:
        super().__init__(entry.runtime_data.station_coordinator)
        self.charger_id = charger_id
        self.entity_description = description
        platform_number = int(entry.data.get(CONF_PLATFORM_NUMBER, 1))
        prefix = charger_prefix(platform_number, charger_id)
        object_id = f"{prefix}_{description.key}"
        self._attr_unique_id = object_id
        self.entity_id = f"sensor.{object_id}"
        self._attr_device_info = {"identifiers": {(DOMAIN, prefix)}}

    @property
    def available(self) -> bool:
        """Return whether the charger exists in the latest station data."""
        return super().available and self.charger_id in (self.coordinator.data or {})

    @property
    def native_value(self) -> Any:
        """Return the current charger-level value."""
        station = (self.coordinator.data or {}).get(self.charger_id)
        if station is None:
            return None
        return self.entity_description.value_fn(station)

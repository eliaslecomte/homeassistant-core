"""Expose typed register readings as sensors."""

from typing import override

from indevolt_modbus import Register

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import NUMBER_RANGES, SELECT_ADDRESSES, SWITCH_ADDRESSES
from .coordinator import IndevoltConfigEntry
from .entity import IndevoltEntity
from .formatting import format_register_value

PARALLEL_UPDATES = 0
UNITS = {
    "W": SensorDeviceClass.POWER,
    "VA": SensorDeviceClass.APPARENT_POWER,
    "var": SensorDeviceClass.REACTIVE_POWER,
    "h": SensorDeviceClass.DURATION,
    "min": SensorDeviceClass.DURATION,
    "V": SensorDeviceClass.VOLTAGE,
    "A": SensorDeviceClass.CURRENT,
    "Hz": SensorDeviceClass.FREQUENCY,
    "°C": SensorDeviceClass.TEMPERATURE,
}
# Registry defaults apply only to new entities, preserving user choices.
DEFAULT_ADDRESSES = {
    1284,
    89,
    124,
    1269,
    1271,
    2250,
    6563,
    6564,
    7512,
    7519,
    7521,
    7553,
    7599,
}

# Keep diagnostic registers as sensors to preserve registry identities.
DIAGNOSTIC_ADDRESSES = {
    1246,
    6008,
    6120,
    6232,
    6344,
    6456,
    6731,
    6010,
    6122,
    6234,
    6346,
    6458,
    6733,
    6108,
    6220,
    6332,
    6444,
    6556,
    6831,
    6593,
    6625,
    6657,
    6689,
    6721,
    6865,
    7241,
    7593,
    7594,
    7595,
    7596,
    7597,
    7598,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IndevoltConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create supported sensors, leaving diagnostic registers disabled by default."""
    controls = NUMBER_RANGES.keys() | SELECT_ADDRESSES | SWITCH_ADDRESSES
    async_add_entities(
        IndevoltSensor(entry, r)
        for r in entry.runtime_data.device.registers
        if r.address not in controls
    )


class IndevoltSensor(IndevoltEntity, SensorEntity):
    """A decoded register value."""

    def __init__(self, entry: IndevoltConfigEntry, register: Register) -> None:
        """Initialize the entity."""
        super().__init__(entry, register)
        self._attr_entity_registry_enabled_default = (
            register.address in DEFAULT_ADDRESSES
        )
        if register.address != 89 and (
            register.group in {"Info", "Event"}
            or register.address in DIAGNOSTIC_ADDRESSES
            or register.unit == "°C"
        ):
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if register.options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = [
                str(v) for v in self.coordinator.device.options(register)
            ]
        else:
            self._attr_native_unit_of_measurement = register.unit
            self._attr_device_class = (
                UNITS.get(register.unit) if register.unit is not None else None
            )
            if register.address == 122:
                self._attr_device_class = SensorDeviceClass.POWER_FACTOR
                self._attr_state_class = SensorStateClass.MEASUREMENT
            elif register.group == "Real Time Data" and register.unit in UNITS:
                self._attr_state_class = SensorStateClass.MEASUREMENT
            elif register.unit == "Wh" and register.group == "Statistics":
                self._attr_device_class = SensorDeviceClass.ENERGY
                self._attr_state_class = SensorStateClass.TOTAL_INCREASING

    @property
    @override
    def native_value(self) -> int | float | str | None:
        """Return the decoded value, including None for unknown codes."""
        value = self.coordinator.value(self.register)
        if value is None:
            return None
        if self.register.display_format:
            return format_register_value(int(value), self.register.display_format)
        return str(int(value)) if self.register.options else value

    @property
    @override
    def extra_state_attributes(self) -> dict[str, int | float | None] | None:
        """Retain the raw value for diagnosis of formatted versions and times."""
        if self.register.display_format:
            return {"raw_value": self.coordinator.value(self.register)}
        return None

"""Expose documented enable/disable settings."""

from typing import Any, override

from indevolt_modbus import Register

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SWITCH_ADDRESSES
from .coordinator import IndevoltConfigEntry
from .entity import IndevoltEntity

PARALLEL_UPDATES = 1
# Enable the documented equivalents of the HTTP integration controls.
DEFAULT_ADDRESSES = {
    1143,
    7266,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IndevoltConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create supported switches."""
    async_add_entities(
        IndevoltSwitch(entry, r)
        for r in entry.runtime_data.device.registers
        if r.address in SWITCH_ADDRESSES
    )


class IndevoltSwitch(IndevoltEntity, SwitchEntity):
    """An explicit zero/one register switch."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: IndevoltConfigEntry, register: Register) -> None:
        """Initialize the entity."""
        super().__init__(entry, register)
        self._attr_entity_registry_enabled_default = (
            register.address in DEFAULT_ADDRESSES
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Treat unknown codes as unknown, rather than truthy."""
        value = self.coordinator.value(self.register)
        return bool(value) if value in (0, 1) else None

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the setting."""
        await self._write(1)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the setting."""
        await self._write(0)

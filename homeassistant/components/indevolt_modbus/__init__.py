"""Integrate Indevolt storage devices using the shared Modbus connection."""

from indevolt_modbus import IndevoltDevice
from modbus_connection import ModbusTcpParams

from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv

from .const import CONF_UNIT_ID, DOMAIN, MESSAGE_SPACING
from .coordinator import IndevoltConfigEntry, IndevoltCoordinator

PLATFORMS = [Platform.NUMBER, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: IndevoltConfigEntry) -> None:
    """Set up an entry; the Modbus integration owns connection lifetime."""
    unit = async_get_unit(
        hass,
        entry,
        ModbusTcpParams(host=entry.data[CONF_HOST], port=entry.data[CONF_PORT]),
        entry.data[CONF_UNIT_ID],
    )
    coordinator = IndevoltCoordinator(
        hass,
        entry,
        IndevoltDevice(
            unit,
            message_spacing=MESSAGE_SPACING,
        ),
    )
    try:
        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        coordinator.async_start()
    except BaseException:
        await coordinator.async_shutdown()
        raise


async def async_unload_entry(hass: HomeAssistant, entry: IndevoltConfigEntry) -> None:
    """Unload an entry and its platform listeners."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.async_shutdown()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Discard obsolete polling options when upgrading existing entries."""
    if entry.version > 1:
        raise ConfigEntryError("Unsupported config entry version")
    if entry.minor_version < 2:
        obsolete = {
            "scan_interval",
            "fast_poll_sensor",
            "fast_poll_interval",
            "message_spacing",
        }
        hass.config_entries.async_update_entry(
            entry,
            options={
                key: value
                for key, value in entry.options.items()
                if key not in obsolete
            },
            minor_version=2,
        )

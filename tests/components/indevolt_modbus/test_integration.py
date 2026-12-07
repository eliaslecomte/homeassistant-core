"""Configuration, polling, control and lifecycle tests."""

# pylint: disable=home-assistant-tests-coordinator-async-refresh

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from modbus_connection import ModbusConnectionError
from modbus_connection.mock import MockModbusUnit
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.indevolt_modbus.number import IndevoltNumber
from homeassistant.components.indevolt_modbus.select import IndevoltSelect
from homeassistant.components.indevolt_modbus.switch import IndevoltSwitch
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

DOMAIN = "indevolt_modbus"
DATA = {"host": "192.0.2.10", "port": 8899, "unit_id": 1}
PREFIX = "homeassistant.components.indevolt_modbus"


async def test_flow_and_duplicate(hass: HomeAssistant, unit: MockModbusUnit) -> None:
    """Flow and duplicate."""

    @asynccontextmanager
    async def temporary(*args):
        yield unit

    with (
        patch(f"{PREFIX}.config_flow.async_get_temporary_unit", temporary),
        patch(f"{PREFIX}.async_setup_entry", return_value=None),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"] == DATA
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"


@pytest.mark.parametrize("invalid", [False, True])
async def test_probe_errors(
    hass: HomeAssistant, unit: MockModbusUnit, invalid: bool
) -> None:
    """Probe errors."""

    @asynccontextmanager
    async def temporary(*args):
        if invalid:
            unit.holding[7534] = 0
        else:
            raise ModbusConnectionError("offline")
        yield unit

    with patch(f"{PREFIX}.config_flow.async_get_temporary_unit", temporary):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"]["base"] == (
            "invalid_device" if invalid else "cannot_connect"
        )


async def test_setup_entities_writes_and_unload(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """Setup entities writes and unload."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, title="Indevolt")
    entry.add_to_hass(hass)
    with (
        patch(f"{PREFIX}.async_get_unit", MagicMock(return_value=unit)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        await entry.runtime_data.async_refresh()
        states = hass.states.async_all("sensor")
        assert any(state.state == "1234" for state in states)
        assert any(state.state == "76.5" for state in states)
        # Exercise the actual control classes, including validation and readback.

        registers = {r.address: r for r in entry.runtime_data.device.registers}
        number = IndevoltNumber(entry, registers[1142])
        select = IndevoltSelect(entry, registers[1144])
        switch = IndevoltSwitch(entry, registers[1143])
        with patch.object(
            entry.runtime_data, "async_request_refresh", new_callable=AsyncMock
        ):
            await number.async_set_native_value(30)
            await select.async_select_option("4")
            await switch.async_turn_on()
            assert unit.holding[1142] == 30
            assert unit.holding[1144] == 4
            assert unit.holding[1143] == 1
            with pytest.raises(HomeAssistantError):
                await number.async_set_native_value(101)
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_failure_retries(hass: HomeAssistant, unit: MockModbusUnit) -> None:
    """Setup failure retries."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, title="Indevolt")
    entry.add_to_hass(hass)
    unit.fail_read(70, ModbusConnectionError("offline"))
    with (
        patch(f"{PREFIX}.async_get_unit", MagicMock(return_value=unit)),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_reconfigure(hass: HomeAssistant, unit: MockModbusUnit) -> None:
    """Reconfigure."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, title="Indevolt")
    entry.add_to_hass(hass)

    @asynccontextmanager
    async def temporary(*args):
        yield unit

    with (
        patch(f"{PREFIX}.config_flow.async_get_temporary_unit", temporary),
        patch(f"{PREFIX}.async_setup_entry", return_value=None),
    ):
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**DATA, "host": "192.0.2.11"}
        )
        assert result["reason"] == "reconfigure_successful"
        assert entry.data["host"] == "192.0.2.11"


@pytest.mark.parametrize("duplicate", [False, True])
async def test_reconfigure_errors(
    hass: HomeAssistant, unit: MockModbusUnit, duplicate: bool
) -> None:
    """Reconfigure errors."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, title="Indevolt")
    entry.add_to_hass(hass)
    new_data = {**DATA, "host": "192.0.2.11"}
    if duplicate:
        MockConfigEntry(domain=DOMAIN, data=new_data, title="Other").add_to_hass(hass)

    @asynccontextmanager
    async def temporary(*args):
        raise ModbusConnectionError("offline")
        yield unit

    with patch(f"{PREFIX}.config_flow.async_get_temporary_unit", temporary):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], new_data
        )
        if duplicate:
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "already_configured"
        else:
            assert result["type"] is FlowResultType.FORM
            assert result["errors"] == {"base": "cannot_connect"}
        assert entry.data == DATA

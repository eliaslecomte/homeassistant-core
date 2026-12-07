"""Exercise the actual Core connection pool and entry lifecycle."""

import asyncio
from collections.abc import Generator
from unittest.mock import patch

from modbus_connection import ModbusConnectionError, ModbusTcpParams
from modbus_connection.mock import MockModbusConnection, MockModbusUnit
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.indevolt_modbus.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.components.modbus import (
    async_get_temporary_unit,
    connection as modbus_connection,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

DOMAIN = "indevolt_modbus"
DATA = {"host": "192.0.2.10", "port": 8899, "unit_id": 1}


@pytest.fixture
def connection(unit: MockModbusUnit) -> Generator[MockModbusConnection]:
    """Replace only the wire backend, leaving Core ownership intact."""
    connection = MockModbusConnection()
    connection.for_unit(1).holding.update(unit.holding)
    with patch(
        "homeassistant.components.modbus.connection.ModbusConnection",
        return_value=connection,
    ):
        yield connection


async def test_pool_probe_and_entry_ownership(
    hass: HomeAssistant, connection: MockModbusConnection
) -> None:
    """A probe shares a loaded entry's connection and cannot close it."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    entry.add_to_hass(hass)
    with patch.object(connection, "close", wraps=connection.close) as close:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        info = modbus_connection.async_get_connection_info(hass)
        assert len(info) == 1
        assert info[0].units == {entry.entry_id: [1]}
        async with async_get_temporary_unit(
            hass, ModbusTcpParams(host=DATA["host"], port=DATA["port"]), 1
        ) as probe:
            assert await probe.read_holding_registers(7534, 1) == [19]
        close.assert_not_called()
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["protocol_version"] == 19
        assert diagnostics["polling"]["message_spacing"] == 2
        assert DATA["host"] not in str(diagnostics)
        worker = entry.runtime_data._worker
        assert worker is not None
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert worker.done()
        close.assert_awaited_once()
        assert not modbus_connection.async_get_connection_info(hass)


async def test_failed_setup_releases_pool(
    hass: HomeAssistant, connection: MockModbusConnection
) -> None:
    """A failed first refresh releases its hold before retrying."""
    connection.for_unit(1).fail_read(70, ModbusConnectionError("offline"))
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    entry.add_to_hass(hass)
    with patch.object(connection, "close", wraps=connection.close) as close:
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        close.assert_awaited_once()
        assert not modbus_connection.async_get_connection_info(hass)
        entry.async_cancel_retry_setup()


async def test_platform_failure_releases_pool(
    hass: HomeAssistant, connection: MockModbusConnection
) -> None:
    """A platform setup exception also releases the shared hold."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    entry.add_to_hass(hass)
    with (
        patch.object(connection, "close", wraps=connection.close) as close,
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=RuntimeError("platform failed"),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_ERROR
        close.assert_awaited_once()
        assert not modbus_connection.async_get_connection_info(hass)


async def test_cancelled_probe_closes_connection(
    hass: HomeAssistant, connection: MockModbusConnection
) -> None:
    """Cancellation unwinds the real temporary-unit context."""
    entered = asyncio.Event()

    async def probe() -> None:
        async with async_get_temporary_unit(
            hass, ModbusTcpParams(host=DATA["host"], port=DATA["port"]), 1
        ):
            entered.set()
            await asyncio.Event().wait()

    with patch.object(connection, "close", wraps=connection.close) as close:
        task = hass.async_create_background_task(probe(), "cancel probe")
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        close.assert_awaited_once()
        assert not modbus_connection.async_get_connection_info(hass)


async def test_shutdown_stops_worker_and_closes_pool(
    hass: HomeAssistant, connection: MockModbusConnection
) -> None:
    """HA stop cancels the scheduler and closes Core's shared connection."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    entry.add_to_hass(hass)
    with patch.object(connection, "close", wraps=connection.close) as close:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        worker = entry.runtime_data._worker
        assert worker is not None
        await hass.async_stop()
        assert worker.done()
        close.assert_awaited_once()
        assert not modbus_connection.async_get_connection_info(hass)


async def test_future_version_rejected(hass: HomeAssistant) -> None:
    """Do not migrate an entry created by newer code."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_diagnostics_before_setup(hass: HomeAssistant) -> None:
    """Failed setup diagnostics do not require runtime data."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA)
    assert await async_get_config_entry_diagnostics(hass, entry) == {
        "setup_complete": False,
        "state": "not_loaded",
    }

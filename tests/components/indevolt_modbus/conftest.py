"""An Indevolt unit on the real modbus-connection mock backend."""

from modbus_connection.mock import MockModbusConnection, MockModbusUnit
import pytest


@pytest.fixture
def unit() -> MockModbusUnit:
    """A protocol V1.9 storage device."""
    unit = MockModbusConnection().for_unit(1)
    unit.holding.update(
        {70: 14501, 7534: 19, 2250: 1234, 7599: 765, 1142: 20, 1144: 1, 1143: 0}
    )
    return unit

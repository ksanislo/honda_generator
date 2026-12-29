"""Tests for platform setup of model-specific entities.

Model-specific entities (fuel sensors, start button, ECO switch) must be created
from the saved config-entry model even when the generator is not connected at
the time Home Assistant loads the integration, and must start working once the
generator connects, without another reload.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.honda_generator import RuntimeData, button, sensor, switch
from custom_components.honda_generator.api import Architecture, DeviceType
from custom_components.honda_generator.button import EngineStartButton
from custom_components.honda_generator.const import (
    CONF_ARCHITECTURE,
    CONF_MODEL,
    CONF_SERIAL,
)
from custom_components.honda_generator.coordinator import HondaGeneratorCoordinator
from custom_components.honda_generator.switch import EcoModeSwitch

FUEL_TYPES = {DeviceType.FUEL_LEVEL, DeviceType.FUEL_REMAINING_TIME}


async def _setup_platforms(
    config_entry: MagicMock, *, connected: bool = False
) -> tuple[HondaGeneratorCoordinator, list]:
    """Run integration-style setup and collect entities from every platform.

    With connected=False the first refresh fails, so the coordinator falls back
    to default data built from the config entry (the generator was off or out
    of range when Home Assistant loaded the integration).
    """
    hass = MagicMock()
    coordinator = HondaGeneratorCoordinator(hass, config_entry)
    if connected:
        coordinator.api = MagicMock(connected=True, model=config_entry.data[CONF_MODEL])
    coordinator.async_refresh = AsyncMock()
    # The test runner's mocked base coordinator does not initialize data.
    coordinator.data = None
    coordinator.last_update_success = connected
    await coordinator.async_first_refresh_or_default()

    config_entry.runtime_data = RuntimeData(coordinator, MagicMock())
    entities: list = []
    for platform in (sensor, button, switch):
        await platform.async_setup_entry(hass, config_entry, entities.extend)
    return coordinator, entities


def _fuel_entities(entities: list) -> dict[DeviceType, sensor.SensorEntity]:
    """Return the fuel sensor entities keyed by device type."""
    return {
        e.entity_description.device_type: e
        for e in entities
        if hasattr(e, "entity_description")
        and getattr(e.entity_description, "device_type", None) in FUEL_TYPES
    }


class TestCoordinatorModel:
    """Test the coordinator's model property."""

    def test_prefers_live_api_model(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        entity_coordinator.config_entry.data = {
            **entity_coordinator.config_entry.data,
            CONF_MODEL: "EU7000is",
        }
        entity_coordinator.api.model = "EU2200i"
        assert entity_coordinator.model == "EU2200i"

    def test_falls_back_to_config_entry_when_offline(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        entity_coordinator.config_entry.data = {
            **entity_coordinator.config_entry.data,
            CONF_MODEL: "EU7000is",
        }
        entity_coordinator.api = None
        assert entity_coordinator.model == "EU7000is"

    def test_falls_back_when_api_has_no_model(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        entity_coordinator.config_entry.data = {
            **entity_coordinator.config_entry.data,
            CONF_MODEL: "EU7000is",
        }
        entity_coordinator.api.model = None
        assert entity_coordinator.model == "EU7000is"


class TestEU7000isSetup:
    """EU7000is fuel and start entities exist regardless of startup connectivity."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initially_connected", [False, True])
    async def test_entities_created_and_recover_on_reconnect(
        self, mock_config_entry: MagicMock, initially_connected: bool
    ) -> None:
        mock_config_entry.data.update(
            {CONF_MODEL: "EU7000is", CONF_SERIAL: "EEJD-1234567"}
        )
        coordinator, entities = await _setup_platforms(
            mock_config_entry, connected=initially_connected
        )

        fuel = _fuel_entities(entities)
        start = [e for e in entities if isinstance(e, EngineStartButton)]
        assert set(fuel) == FUEL_TYPES
        assert len(start) == 1
        if not initially_connected:
            assert not start[0].available
            assert all(not e.available for e in fuel.values())

        # The generator connects: the same entities pick up fresh data without
        # another platform setup (reload).
        coordinator.api = MagicMock(connected=True)
        coordinator._has_connected_once = True
        coordinator.last_update_success = True
        expected = {DeviceType.FUEL_LEVEL: 66, DeviceType.FUEL_REMAINING_TIME: 558}
        for device_type, value in expected.items():
            coordinator.get_device_by_id(device_type, 1).state = value

        for device_type, entity in fuel.items():
            entity._handle_coordinator_update()
            assert entity.available
            assert entity.native_value == expected[device_type]
        assert start[0].available
        # Creating/refreshing the button must never start the engine by itself.
        coordinator.api.engine_start.assert_not_called()


class TestOfflineSetupModelMatrix:
    """Offline setup registers only the features the saved model supports."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "architecture", "has_fuel", "has_start", "has_eco_switch"),
        [
            ("EU2200i", Architecture.POLL, False, False, False),
            ("EU3200i", Architecture.PUSH, True, False, False),
            ("EM5000SX", Architecture.POLL, False, True, True),
            ("EM6500SX", Architecture.POLL, False, True, True),
            ("EU7000is", Architecture.POLL, True, True, False),
            ("Unknown", Architecture.POLL, False, False, False),
        ],
    )
    async def test_model_capabilities(
        self,
        mock_config_entry: MagicMock,
        model: str,
        architecture: Architecture,
        has_fuel: bool,
        has_start: bool,
        has_eco_switch: bool,
    ) -> None:
        mock_config_entry.data.update(
            {CONF_MODEL: model, CONF_ARCHITECTURE: architecture.value}
        )
        _, entities = await _setup_platforms(mock_config_entry)

        assert len(_fuel_entities(entities)) == (2 if has_fuel else 0)
        assert any(isinstance(e, EngineStartButton) for e in entities) is has_start
        eco_switches = [e for e in entities if isinstance(e, EcoModeSwitch)]
        assert bool(eco_switches) is has_eco_switch
        # Created while offline, so not yet usable.
        assert all(not e.available for e in eco_switches)


class TestOutputVoltageSensor:
    """Output Voltage is hidden on models where its source byte is unreliable."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "has_voltage"),
        [
            ("EU2200i", True),
            ("EM5000SX", False),
            ("EM6500SX", False),
            ("EU7000is", False),
            ("Unknown", True),
        ],
    )
    async def test_poll_models(
        self, mock_config_entry: MagicMock, model: str, has_voltage: bool
    ) -> None:
        mock_config_entry.data.update({CONF_MODEL: model})
        _, entities = await _setup_platforms(mock_config_entry)
        voltage = [
            e
            for e in entities
            if getattr(getattr(e, "entity_description", None), "device_type", None)
            == DeviceType.OUTPUT_VOLTAGE
        ]
        assert len(voltage) == (1 if has_voltage else 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connected", [False, True])
    async def test_eu7000is_hidden_whether_or_not_connected(
        self, mock_config_entry: MagicMock, connected: bool
    ) -> None:
        mock_config_entry.data.update({CONF_MODEL: "EU7000is"})
        _, entities = await _setup_platforms(mock_config_entry, connected=connected)
        assert not any(
            getattr(getattr(e, "entity_description", None), "device_type", None)
            == DeviceType.OUTPUT_VOLTAGE
            for e in entities
        )

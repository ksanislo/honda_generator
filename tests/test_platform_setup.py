"""Tests for platform setup of model-specific entities.

Model-specific entities (fuel sensors, start button, ECO switch) must be created
from the saved config-entry model even when the generator is not connected at
the time Home Assistant loads the integration.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from custom_components.honda_generator import button, sensor, switch
from custom_components.honda_generator.button import EngineStartButton
from custom_components.honda_generator.coordinator import HondaGeneratorCoordinator
from custom_components.honda_generator.switch import EcoModeSwitch


def _offline_coordinator(
    coordinator: HondaGeneratorCoordinator, model: str
) -> HondaGeneratorCoordinator:
    """Simulate a setup where the first connection failed (no API yet)."""
    coordinator.config_entry.data = {**coordinator.config_entry.data, "model": model}
    coordinator.data.model = model
    coordinator.api = None
    return coordinator


async def _setup(platform, coordinator: HondaGeneratorCoordinator) -> list:
    """Run a platform's async_setup_entry and return the entities it added."""
    config_entry = coordinator.config_entry
    config_entry.runtime_data = MagicMock(coordinator=coordinator)
    added: list = []
    await platform.async_setup_entry(MagicMock(), config_entry, added.extend)
    return added


def _keys(entities: list) -> set[str]:
    return {
        e.entity_description.key for e in entities if hasattr(e, "entity_description")
    }


class TestCoordinatorModel:
    """Test the coordinator's model property."""

    def test_prefers_live_api_model(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        entity_coordinator.config_entry.data = {
            **entity_coordinator.config_entry.data,
            "model": "EU7000is",
        }
        entity_coordinator.api.model = "EU2200i"
        assert entity_coordinator.model == "EU2200i"

    def test_falls_back_to_config_entry_when_offline(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        _offline_coordinator(entity_coordinator, "EU7000is")
        assert entity_coordinator.model == "EU7000is"

    def test_falls_back_when_api_has_no_model(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        entity_coordinator.config_entry.data = {
            **entity_coordinator.config_entry.data,
            "model": "EU7000is",
        }
        entity_coordinator.api.model = None
        assert entity_coordinator.model == "EU7000is"


class TestOfflineSetup:
    """Model-specific entities are created when the generator is offline."""

    @pytest.mark.asyncio
    async def test_eu7000is_fuel_sensors_created_offline(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        coordinator = _offline_coordinator(entity_coordinator, "EU7000is")
        keys = _keys(await _setup(sensor, coordinator))
        assert {"fuel_level", "fuel_remaining_time"} <= keys

    @pytest.mark.asyncio
    async def test_eu7000is_start_button_created_offline(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        coordinator = _offline_coordinator(entity_coordinator, "EU7000is")
        entities = await _setup(button, coordinator)
        assert any(isinstance(e, EngineStartButton) for e in entities)

    @pytest.mark.asyncio
    async def test_em5000sx_eco_switch_created_offline(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        coordinator = _offline_coordinator(entity_coordinator, "EM5000SX")
        entities = await _setup(switch, coordinator)
        assert any(isinstance(e, EcoModeSwitch) for e in entities)

    @pytest.mark.asyncio
    async def test_eu2200i_gets_no_model_specific_entities(
        self, entity_coordinator: HondaGeneratorCoordinator
    ) -> None:
        coordinator = _offline_coordinator(entity_coordinator, "EU2200i")
        keys = _keys(await _setup(sensor, coordinator))
        assert not {"fuel_level", "fuel_remaining_time"} & keys
        buttons = await _setup(button, coordinator)
        assert not any(isinstance(e, EngineStartButton) for e in buttons)
        assert await _setup(switch, coordinator) == []

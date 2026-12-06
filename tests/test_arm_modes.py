"""Arm modes: HOME on a PowerMaster, STAY and NIGHT on a DSC panel (#4)."""

from __future__ import annotations

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.visonicalarm.const import DOMAIN

from .conftest import FakeApi
from .fixtures import DSC_STATE_SETS

PANEL = "alarm_control_panel.example_house"
F = AlarmControlPanelEntityFeature


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def _as_dsc(hass: HomeAssistant, entry: MockConfigEntry, api: FakeApi) -> None:
    """Serve the DSC panel's state sets and reload."""
    api.panel_info["state_sets"] = DSC_STATE_SETS
    await _reload(hass, entry)


async def _with_partition(
    hass: HomeAssistant, entry: MockConfigEntry, api: FakeApi, state: str, status: str = ""
) -> None:
    api.status["partitions"][0]["state"] = state
    api.status["partitions"][0]["status"] = status
    await _reload(hass, entry)


def _zone_entity(hass: HomeAssistant, device_id: int) -> str:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"visonic_zone_{device_id}")
    assert entity_id is not None
    return entity_id


async def _arm(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call(
        "alarm_control_panel",
        service,
        {ATTR_ENTITY_ID: PANEL, "code": "1234"},
        blocking=True,
    )


async def test_powermaster_arms_home_with_home(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_api: FakeApi
) -> None:
    """A panel that lists HOME keeps sending HOME and offers no night mode."""
    features = hass.states.get(PANEL).attributes[ATTR_SUPPORTED_FEATURES]
    assert features & F.ARM_HOME
    assert features & F.ARM_AWAY
    assert not features & F.ARM_NIGHT

    await _arm(hass, "alarm_arm_home")
    assert fake_api.set_state_calls == ["HOME"]


async def test_dsc_offers_home_away_and_night(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_api: FakeApi
) -> None:
    """STAY counts as the panel's home mode, and NIGHT is offered too."""
    await _as_dsc(hass, setup_integration, fake_api)

    features = hass.states.get(PANEL).attributes[ATTR_SUPPORTED_FEATURES]
    assert features & F.ARM_HOME
    assert features & F.ARM_AWAY
    assert features & F.ARM_NIGHT


async def test_dsc_arm_home_sends_stay(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Arm home sends STAY, arm night NIGHT, arm away AWAY."""
    await _as_dsc(hass, setup_integration, fake_api)

    await _arm(hass, "alarm_arm_home")
    await _arm(hass, "alarm_arm_night")
    await _arm(hass, "alarm_arm_away")
    assert fake_api.set_state_calls == ["STAY", "NIGHT", "AWAY"]


async def test_arm_night_needs_the_code(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Arm night checks the code like the other arm modes."""
    await _as_dsc(hass, setup_integration, fake_api)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_night",
            {ATTR_ENTITY_ID: PANEL, "code": "9999"},
            blocking=True,
        )
    assert fake_api.set_state_calls == []


@pytest.mark.parametrize(
    ("panel_state", "status", "expected"),
    [
        ("STAY", "", "armed_home"),
        ("NIGHT", "", "armed_night"),
        ("STAY", "EXIT", "arming"),
        ("NIGHT", "EXIT", "arming"),
        ("HOME", "", "armed_home"),
    ],
)
async def test_panel_state_from_the_partition(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_api: FakeApi,
    panel_state: str,
    status: str,
    expected: str,
) -> None:
    """STAY and NIGHT armed at the keypad show as armed home and armed night."""
    await _with_partition(hass, setup_integration, fake_api, panel_state, status)
    assert hass.states.get(PANEL).state == expected


@pytest.mark.parametrize("panel_state", ["STAY", "NIGHT", "HOME", "AWAY"])
async def test_alarm_while_armed_is_triggered(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_api: FakeApi,
    panel_state: str,
) -> None:
    """An alarm in any armed mode shows as triggered."""
    fake_api.alarms = [{"device_type": "ZONE", "zone": 3}]
    await _with_partition(hass, setup_integration, fake_api, panel_state)
    assert hass.states.get(PANEL).state == "triggered"


async def test_interior_zones_rest_while_armed_stay(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Armed STAY, interior zones are not live and the others are, as armed HOME."""
    interior = _zone_entity(hass, 828778)  # INTERIOR motion
    perimeter = _zone_entity(hass, 828776)  # HOME_DELAY motion

    for panel_state in ("HOME", "STAY"):
        await _with_partition(hass, setup_integration, fake_api, panel_state)
        assert hass.states.get(interior).state == STATE_OFF, panel_state
        assert hass.states.get(perimeter).state == STATE_ON, panel_state

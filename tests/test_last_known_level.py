"""A STREAM battery level keeps its last reading while the device is off, and across restarts."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from homeassistant.core import State
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components.ecoflow_cloud.devices.data_coordinator import EcoflowBroadcastDataHolder
from custom_components.ecoflow_cloud.devices.internal.stream_ac_5000 import StreamAC5000
from custom_components.ecoflow_cloud.devices.internal.stream_pack import StreamPack, build_packs
from custom_components.ecoflow_cloud.api import EcoflowSystem
from custom_components.ecoflow_cloud.sensor import LastKnownLevelSensorEntity, WattsSensorEntity

from .helpers import detach, fake_client, make_device

SN = "ES22TEST00000001"
ENTITY_ID = "sensor.stream_battery_level"
READ_AT = datetime(2026, 11, 27, 8, 30, tzinfo=UTC)


def _unit(hass) -> StreamAC5000:
    device = make_device(StreamAC5000, SN, "STREAM_AC_5000")
    device.configure(hass)
    return device  # type: ignore[return-value]


def _sensor_for(device, key: str):
    (sensor,) = [s for s in device.sensors(fake_client()) if getattr(s, "mqtt_key", None) == key]
    return detach(sensor)


def _tick(device, changed: bool):
    device.coordinator.data = EcoflowBroadcastDataHolder(device.data, changed)


def _report(device, sensor, **params):
    device.data.params.update(params)
    device.status_tracker.on_data_received()
    _tick(device, changed=True)
    sensor._handle_coordinator_update()


def _switch_off(device, *sensors):
    device.status_tracker.on_explicit_status(False)
    _tick(device, changed=False)
    for sensor in sensors:
        sensor._handle_coordinator_update()


@pytest.fixture
def add(hass):
    """Add sensors the way the platform would, and remove their coordinator listeners afterwards."""
    added = []

    async def _add(sensor):
        sensor.hass = hass
        sensor.entity_id = ENTITY_ID
        await sensor.async_added_to_hass()
        added.append(sensor)

    yield _add
    for sensor in added:
        sensor._call_on_remove_callbacks()


async def test_main_unit_and_system_levels_are_last_known(hass):
    device = _unit(hass)
    assert isinstance(_sensor_for(device, "soc"), LastKnownLevelSensorEntity)
    assert isinstance(_sensor_for(device, "sysEnergyStreamReport.bpSoc"), LastKnownLevelSensorEntity)
    assert not isinstance(_sensor_for(device, "bmsBattSoc"), LastKnownLevelSensorEntity)


async def test_offline_unit_keeps_its_last_level(hass):
    device = _unit(hass)
    level = _sensor_for(device, "soc")
    _report(device, level, soc=63.0)
    _switch_off(device, level)
    assert level.available
    assert level.native_value == 63.0


async def test_reset_on_offline_leaves_the_level_alone(hass):
    device = _unit(hass)  # make_device turns reset_sensors_on_offline on
    level = _sensor_for(device, "soc")
    _report(device, level, soc=63.0)
    _switch_off(device, level)
    assert device.data.params["soc"] == 63.0
    assert level.native_value == 63.0


async def test_other_sensors_still_turn_unavailable(hass):
    device = _unit(hass)
    power = detach(WattsSensorEntity(fake_client(), device, "bpPower", "Battery Power"))
    _report(device, power, bpPower=470.0)
    _switch_off(device, power)
    assert not power.available


async def test_last_reading_is_the_time_of_the_last_report(hass, freezer):
    device = _unit(hass)
    level = _sensor_for(device, "soc")
    freezer.move_to(READ_AT)
    _report(device, level, soc=63.0)
    freezer.move_to("2026-11-27 12:00:00+00:00")
    _switch_off(device, level)
    assert level.extra_state_attributes["last_reading"] == READ_AT


async def test_level_and_last_reading_are_restored_after_a_restart(hass, add):
    mock_restore_cache_with_extra_data(
        hass,
        (
            (
                State(ENTITY_ID, "58.0", {"last_reading": READ_AT.isoformat()}),
                {"native_value": 58.0, "native_unit_of_measurement": "%"},
            ),
        ),
    )
    device = _unit(hass)
    level = _sensor_for(device, "soc")
    await add(level)
    _switch_off(device, level)
    assert level.available
    assert level.native_value == 58.0
    assert level.extra_state_attributes["last_reading"] == READ_AT


async def test_a_live_reading_wins_over_the_restored_one(hass, add):
    mock_restore_cache_with_extra_data(
        hass,
        ((State(ENTITY_ID, "58.0"), {"native_value": 58.0, "native_unit_of_measurement": "%"}),),
    )
    device = _unit(hass)
    level = _sensor_for(device, "soc")
    await add(level)
    _report(device, level, soc=71.0)
    assert level.native_value == 71.0


async def test_level_never_read_is_unavailable(hass, add):
    device = _unit(hass)
    level = _sensor_for(device, "soc")
    await add(level)
    assert not level.available


async def test_offline_pack_keeps_its_last_level(hass):
    units = {sn: make_device(StreamAC5000, sn, "STREAM_AC_5000") for sn in ("ES21TEST00000001", SN)}
    system = EcoflowSystem("200", "STREAM 0001", list(units), "ES21TEST00000001", dict.fromkeys(units, True))
    (pack,) = build_packs([system], dict(units))
    assert isinstance(pack, StreamPack)
    pack.configure(hass)
    level = _sensor_for(pack, "sysEnergyStreamReport.bpSoc")
    assert isinstance(level, LastKnownLevelSensorEntity)
    pack.data.params["sysEnergyStreamReport.bpSoc"] = 44.0
    _tick(pack, changed=True)
    level._handle_coordinator_update()
    for unit in units.values():
        unit.status_tracker.on_explicit_status(False)
    _tick(pack, changed=False)
    level._handle_coordinator_update()
    assert pack.status_tracker.is_offline
    assert level.available
    assert level.native_value == 44.0

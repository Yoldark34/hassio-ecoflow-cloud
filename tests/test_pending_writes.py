"""STREAM system settings written while the device is offline wait, and are applied once it reports again."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import State
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.ecoflow_cloud.api import EcoflowSystem
from custom_components.ecoflow_cloud.devices.data_holder import PreparedData
from custom_components.ecoflow_cloud.devices.data_coordinator import EcoflowBroadcastDataHolder
from custom_components.ecoflow_cloud.devices.internal.stream_ac_5000 import StreamAC5000
from custom_components.ecoflow_cloud.devices.internal.stream_pack import StreamPack, build_packs
from custom_components.ecoflow_cloud.devices.pending_writes import RETRY_AFTER, PendingWrites

from .helpers import detach, make_device

SN = "ES22TEST00000001"
OTHER_SN = "ES21TEST00000001"
STORE_KEY = f"ecoflow_cloud.{SN}.pending_writes"
NOW = datetime(2026, 11, 28, 18, 0, tzinfo=UTC)

SETTINGS = {
    "cmsMaxChgSoc": 80,
    "cmsMinDsgSoc": 10,
    "chgPowLimit": 3000,
    "feedGridModePowLimit": 900,
    "workMode": 1,
    "powerParameterConfig.feedToGridLimitOnOff": True,
}


class RecordingClient:
    """Records what is published, and updates the target state the way the real client does."""

    def __init__(self, *devices: Any, open_api: bool = False):
        self.devices = {d.device_info.sn: d for d in devices}
        self.has_open_api = open_api
        self.sent: list[tuple[str, dict[str, Any], Any]] = []

    def send_set_message(self, device_sn: str, mqtt_state: dict[str, Any], command: Any) -> None:
        self.devices[device_sn].data.update_to_target_state(mqtt_state)
        self.sent.append((getattr(command, "target_sn", None) or device_sn, mqtt_state, command))

    def states(self) -> list[dict[str, Any]]:
        return [{key.strip("'"): value for key, value in state.items()} for _, state, _ in self.sent]


@pytest.fixture(autouse=True)
def _clock(freezer):
    freezer.move_to(NOW)
    return freezer


def _unit(hass, sn: str = SN) -> StreamAC5000:
    device = make_device(StreamAC5000, sn, "STREAM_AC_5000")
    device.configure(hass)
    return device  # type: ignore[return-value]


def _report(device, **params: Any) -> None:
    """A report from the device itself, as MQTT delivers it."""
    device.data.add_data(PreparedData(None, {"params": params}, None, is_auto=True))
    device.coordinator.data = EcoflowBroadcastDataHolder(device.data, True)


def _online(device, **params: Any) -> None:
    _report(device, **{**SETTINGS, **params})


def _offline(device) -> None:
    device.status_tracker.on_explicit_status(False)
    device.coordinator.data = EcoflowBroadcastDataHolder(device.data, False)


def _back_online(device, **params: Any) -> None:
    """The batteries come back: the first report marks them online, the next ones carry on."""
    _online(device, **params)
    _online(device, **params)


def _entity(device, client, key: str):
    entities = [*device.numbers(client), *device.switches(client), *device.selects(client)]
    (entity,) = [e for e in entities if e.mqtt_key == key]
    return detach(entity)


def _setup(hass, open_api: bool = False):
    device = _unit(hass)
    client = RecordingClient(device, open_api=open_api)
    _online(device)
    _offline(device)
    return device, client


async def test_offline_write_is_queued_and_shown(hass):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    assert client.sent == []
    assert max_charge.available
    assert max_charge.native_value == 90
    assert max_charge.extra_state_attributes["pending"] == {
        "value": 90,
        "requested_at": NOW.isoformat(),
        "expires_at": (NOW + timedelta(hours=12)).isoformat(),
    }


async def test_online_write_is_sent_at_once(hass):
    device = _unit(hass)
    client = RecordingClient(device)
    _online(device)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    assert client.states() == [{"cmsMaxChgSoc": 90}]
    assert max_charge.extra_state_attributes["pending"] is None


async def test_settings_never_read_stay_unavailable_offline(hass):
    device = _unit(hass)
    client = RecordingClient(device)
    _offline(device)
    assert not _entity(device, client, "cmsMaxChgSoc").available


async def test_pending_write_is_sent_once_the_device_reports_again(hass):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    _online(device)  # the first report only tells the device is back
    assert client.sent == []
    _online(device)
    assert client.states() == [{"cmsMaxChgSoc": 90}]


async def test_pack_setting_goes_to_the_master(hass):
    units = {sn: _unit(hass, sn) for sn in (OTHER_SN, SN)}
    system = EcoflowSystem("200", "STREAM 0001", list(units), SN, dict.fromkeys(units, True))
    (pack,) = build_packs([system], dict(units))
    assert isinstance(pack, StreamPack)
    pack.configure(hass)
    client = RecordingClient(pack, *units.values())
    for unit in units.values():
        _online(unit)
        _offline(unit)
    work_mode = _entity(pack, client, "workMode")
    work_mode.select_option(next(o for o in work_mode.options if work_mode.options_dict()[o] != 1))
    assert client.sent == []
    _back_online(units[SN])
    assert [target for target, _, _ in client.sent] == [SN]


async def test_max_and_min_written_offline_both_reach_the_device(hass):
    device, client = _setup(hass)
    await _entity(device, client, "cmsMaxChgSoc").async_set_native_value(95)
    await _entity(device, client, "cmsMinDsgSoc").async_set_native_value(5)
    _back_online(device)
    last = client.sent[-1][2]._payload.socLimits
    assert (last.cmsMaxChgSoc, last.cmsMinDsgSoc) == (95, 5)


async def test_confirmed_write_is_cleared(hass):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    _back_online(device)
    _online(device, cmsMaxChgSoc=90)
    assert max_charge.extra_state_attributes["pending"] is None
    assert device.pending_writes.get("cmsMaxChgSoc") is None


async def test_unconfirmed_write_is_resent_then_dropped(hass, _clock):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    _back_online(device)
    _online(device)  # still 80: too early to resend
    assert len(client.sent) == 1
    for _ in range(2):
        _clock.tick(RETRY_AFTER + timedelta(seconds=1))
        _online(device)
    assert len(client.sent) == 3
    _clock.tick(RETRY_AFTER + timedelta(seconds=1))
    _online(device)
    assert len(client.sent) == 3
    assert device.pending_writes.get("cmsMaxChgSoc") is None
    assert max_charge.native_value == 80


async def test_expired_write_is_dropped_at_reconnect(hass, _clock):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    _clock.tick(timedelta(hours=12, minutes=1))
    _back_online(device)
    assert client.sent == []
    assert device.pending_writes.get("cmsMaxChgSoc") is None
    assert max_charge.native_value == 80


async def test_pending_writes_survive_a_restart(hass, hass_storage):
    device, client = _setup(hass)
    await _entity(device, client, "cmsMaxChgSoc").async_set_native_value(90)
    await hass.async_block_till_done()
    assert hass_storage[STORE_KEY]["data"] == {"cmsMaxChgSoc": {"value": 90, "requested_at": NOW.isoformat()}}

    restarted = _unit(hass)
    await restarted.async_restore_state()
    client = RecordingClient(restarted)
    max_charge = _entity(restarted, client, "cmsMaxChgSoc")
    _offline(restarted)
    assert max_charge.available
    assert max_charge.native_value == 90
    _back_online(restarted)
    assert client.states() == [{"cmsMaxChgSoc": 90}]


async def test_expired_writes_are_not_restored(hass, hass_storage):
    old = (NOW - timedelta(hours=13)).isoformat()
    hass_storage[STORE_KEY] = {"version": 1, "key": STORE_KEY, "data": {"cmsMaxChgSoc": {"value": 90, "requested_at": old}}}
    device = _unit(hass)
    await device.async_restore_state()
    assert device.pending_writes.get("cmsMaxChgSoc") is None


async def test_writing_the_reported_value_back_cancels(hass):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    await max_charge.async_set_native_value(80)
    assert device.pending_writes.get("cmsMaxChgSoc") is None
    assert max_charge.native_value == 80
    _back_online(device)
    assert client.sent == []


async def test_last_offline_write_wins(hass):
    device, client = _setup(hass)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    await max_charge.async_set_native_value(95)
    _back_online(device)
    assert client.states() == [{"cmsMaxChgSoc": 95}]


async def test_open_api_and_app_api_settings_are_both_queued(hass):
    device, client = _setup(hass, open_api=True)
    feed_in = _entity(device, client, "powerParameterConfig.feedToGridLimitOnOff")
    feed_in.turn_off()
    await _entity(device, client, "chgPowLimit").async_set_native_value(2000)
    assert client.sent == []
    assert not feed_in.is_on
    _back_online(device)
    assert sorted(k for state in client.states() for k in state) == [
        "chgPowLimit",
        "powerParameterConfig.feedToGridLimitOnOff",
    ]


async def test_unit_switches_still_turn_unavailable(hass):
    device, client = _setup(hass)
    _online(device, acOutEnabled=1)
    _offline(device)
    ac_output = _entity(device, client, "acOutEnabled")
    assert not ac_output.available
    ac_output.turn_on()
    assert client.states() == [{"acOutEnabled": 1}]


def test_pending_writes_need_a_device_with_system_settings():
    assert isinstance(make_device(StreamAC5000, SN, "STREAM_AC_5000").pending_writes, PendingWrites)


async def test_entity_not_added_yet_follows_pending_writes(hass):
    device, client = _setup(hass)
    entities = [*device.numbers(client)]
    (max_charge,) = [e for e in entities if e.mqtt_key == "cmsMaxChgSoc"]
    await max_charge.async_set_native_value(90)  # not detached, not added to hass
    assert max_charge.native_value == 90


async def test_pending_write_waits_for_a_report_that_carries_the_setting(hass, hass_storage):
    # after a restart with the batteries off, min discharge is unknown until they report it
    hass_storage[STORE_KEY] = {
        "version": 1,
        "key": STORE_KEY,
        "data": {"cmsMaxChgSoc": {"value": 95, "requested_at": NOW.isoformat()}},
    }
    device = _unit(hass)
    await device.async_restore_state()
    client = RecordingClient(device)
    _entity(device, client, "cmsMaxChgSoc")
    _offline(device)
    _report(device, soc=50)
    _report(device, soc=50)
    assert client.sent == []
    _report(device, cmsMaxChgSoc=80, cmsMinDsgSoc=15)
    limits = client.sent[-1][2]._payload.socLimits
    assert (limits.cmsMaxChgSoc, limits.cmsMinDsgSoc) == (95, 15)


@pytest.fixture
def add(hass):
    """Add entities the way the platform would, and remove their coordinator listeners afterwards."""
    added = []

    async def _add(entity, entity_id: str):
        entity.hass = hass
        entity.entity_id = entity_id
        await entity.async_added_to_hass()
        added.append(entity)
        return entity

    yield _add
    for entity in added:
        entity._call_on_remove_callbacks()


def _restarted_offline(hass, *states: State) -> tuple[StreamAC5000, RecordingClient]:
    """Home Assistant starts while the batteries are off: nothing reported, only the saved states."""
    mock_restore_cache(hass, states)
    device = _unit(hass)
    _offline(device)
    return device, RecordingClient(device)


async def test_settings_restore_their_last_value_after_a_restart_offline(hass, add):
    device, client = _restarted_offline(
        hass,
        State("number.max_charge", "80"),
        State("switch.feed_in", "off"),
        State("select.work_mode", "Scheduled"),
    )
    max_charge = await add(_entity(device, client, "cmsMaxChgSoc"), "number.max_charge")
    client.has_open_api = True
    feed_in = await add(_entity(device, client, "powerParameterConfig.feedToGridLimitOnOff"), "switch.feed_in")
    work_mode = await add(_entity(device, client, "workMode"), "select.work_mode")
    assert (max_charge.available, max_charge.native_value) == (True, 80)
    assert (feed_in.available, feed_in.is_on) == (True, False)
    assert (work_mode.available, work_mode.current_option) == (True, "Scheduled")


async def test_restored_setting_can_be_written_offline(hass, add):
    device, client = _restarted_offline(hass, State("number.max_charge", "80"))
    max_charge = await add(_entity(device, client, "cmsMaxChgSoc"), "number.max_charge")
    await max_charge.async_set_native_value(90)
    assert client.sent == []
    _back_online(device)
    assert client.states() == [{"cmsMaxChgSoc": 90}]


async def test_writing_the_restored_value_back_holds_nothing(hass, add):
    device, client = _restarted_offline(hass, State("number.max_charge", "80"))
    max_charge = await add(_entity(device, client, "cmsMaxChgSoc"), "number.max_charge")
    await max_charge.async_set_native_value(80)
    assert device.pending_writes.get("cmsMaxChgSoc") is None


async def test_unavailable_saved_state_is_not_restored(hass, add):
    device, client = _restarted_offline(hass, State("number.max_charge", "unavailable"))
    max_charge = await add(_entity(device, client, "cmsMaxChgSoc"), "number.max_charge")
    assert not max_charge.available


async def test_a_report_replaces_the_restored_value(hass, add):
    device, client = _restarted_offline(hass, State("number.max_charge", "80"))
    max_charge = await add(_entity(device, client, "cmsMaxChgSoc"), "number.max_charge")
    _online(device, cmsMaxChgSoc=95)
    max_charge._handle_coordinator_update()
    assert max_charge.native_value == 95


async def test_unit_switches_do_not_restore(hass, add):
    device, client = _restarted_offline(hass, State("switch.ac_output", "on"))
    ac_output = await add(_entity(device, client, "acOutEnabled"), "switch.ac_output")
    assert not ac_output.available


async def test_device_listed_online_but_silent_holds_the_write(hass, _clock):
    # the cloud's device list says online minutes after the batteries went off
    device = _unit(hass)
    client = RecordingClient(device)
    _online(device)
    _offline(device)
    _clock.tick(timedelta(minutes=10))
    device.status_tracker.on_explicit_status(True)
    max_charge = _entity(device, client, "cmsMaxChgSoc")
    await max_charge.async_set_native_value(90)
    assert client.sent == []
    _back_online(device)
    assert client.states() == [{"cmsMaxChgSoc": 90}]


async def test_pack_listed_online_but_silent_holds_the_write(hass, _clock):
    units = {sn: _unit(hass, sn) for sn in (OTHER_SN, SN)}
    system = EcoflowSystem("200", "STREAM 0001", list(units), SN, dict.fromkeys(units, True))
    (pack,) = build_packs([system], dict(units))
    pack.configure(hass)
    client = RecordingClient(pack, *units.values())
    for unit in units.values():
        _online(unit)
        _offline(unit)
    _clock.tick(timedelta(minutes=10))
    units[SN].status_tracker.on_explicit_status(True)
    await _entity(pack, client, "cmsMaxChgSoc").async_set_native_value(90)
    assert client.sent == []

from __future__ import annotations

import inspect
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, Self, cast

import jsonpath_ng.ext as jp
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers import device_registry as dr
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers.entity import DeviceInfo, Entity, EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from jsonpath_ng import JSONPath

from .. import ECOFLOW_DOMAIN
from ..api import EcoflowApiClient, Message
from ..devices import BaseDevice
from ..devices.data_coordinator import DeviceDataCoordinator
from ..devices.pending_writes import MISSING, PendingWrites

ATTR_PENDING = "pending"


class EcoFlowAbstractEntity(Entity):
    _attr_has_entity_name = True

    def __init__(self, client: EcoflowApiClient, device: BaseDevice, title: str, key: str):
        self._client: EcoflowApiClient = client
        self._device: BaseDevice = device
        self._attr_name: str = title
        self._attr_unique_id: str = self._gen_unique_id(self._device.device_data.sn, key)

    @property
    def device_info(self) -> DeviceInfo | None:
        name = self._device.device_data.name
        if self._device.device_data.display_name:
            name = self._device.device_data.display_name
        info = DeviceInfo(
            identifiers={(ECOFLOW_DOMAIN, f"{self._type_prefix()}{self._device.device_data.sn}")},
            manufacturer="EcoFlow",
            name=name,
            model=self._device.device_data.device_type,
            serial_number=self._device.device_data.sn,
        )
        if self._device.suggested_area:
            info["suggested_area"] = self._device.suggested_area
        pack = getattr(self._device, "pack", None)
        if pack is not None:
            # units of a pack show under it, like the app's system view
            pack_id = (ECOFLOW_DOMAIN, f"{self._type_prefix()}{pack.device_data.sn}")
            registered = dr.async_get(self.hass).async_get_device(identifiers={pack_id}) if self.hass else None
            if registered is not None:
                info["via_device_id"] = registered.id
            else:
                # first start only: the pack's own entities may not have registered it yet
                info["via_device"] = pack_id
        return info

    def _type_prefix(self):
        return "api-" if self._device.device_info.public_api else ""

    def _gen_unique_id(self, sn: str, key: str) -> str:
        return (
            "ecoflow-"
            + self._type_prefix()
            + sn
            + "-"
            + key.replace(".", "-").replace("_", "-").replace("[", "-").replace("]", "-")
        )

    def title(self) -> str:
        return self._attr_name

    def with_category(self, category: EntityCategory) -> Self:
        self._attr_entity_category = category
        return self

    def with_device_class(self, device_class: str) -> Self:
        self._attr_device_class = device_class
        return self

    def with_icon(self, icon: str) -> Self:
        self._attr_icon = icon
        return self

    def with_state_class(self, state_class: str | None) -> Self:
        self._attr_state_class = state_class
        return self

    def with_unit_of_measurement(self, unit: str | None) -> Self:
        self._attr_native_unit_of_measurement = unit
        return self


class EcoFlowAbstractDataEntity(EcoFlowAbstractEntity, CoordinatorEntity[DeviceDataCoordinator]):
    _attr_should_poll = False

    def __init__(self, client: EcoflowApiClient, device: BaseDevice, title: str, key: str):
        CoordinatorEntity.__init__(self, device.coordinator)
        EcoFlowAbstractEntity.__init__(self, client, device, title, key)


class EcoFlowDictEntity(EcoFlowAbstractDataEntity):
    def __init__(
        self,
        client: EcoflowApiClient,
        device: BaseDevice,
        mqtt_key: str,
        title: str,
        enabled: bool = True,
        auto_enable: bool = False,
        diagnostic: bool | None = None,
    ):
        super().__init__(client, device, title, mqtt_key)

        self.__mqtt_key = mqtt_key
        self._mqtt_key_adopted = self._adopt_json_key(mqtt_key)
        self._mqtt_key_expr = jp.parse(self._mqtt_key_adopted)
        self._multiple_value_sum = False

        self._auto_enable = auto_enable
        if auto_enable and not enabled:
            # auto_enable is meant to let whichever key variant actually
            # reports data win, by flipping enabled_default once _updated()
            # sees a value. But HA decides whether a *new* registry entry
            # starts enabled/visible at the moment this entity is first
            # added to hass - which happens synchronously, before any
            # coordinator update (and therefore before _updated() could ever
            # have run) can occur. So on a real first-time setup, that flip
            # always came too late and the entity always started hidden and
            # disabled, regardless of auto_enable. quota_all() already
            # populated device.data.params before sensors() is called, so
            # check it directly here instead of waiting for the first
            # coordinator tick.
            enabled = len(self._mqtt_key_expr.find(device.data.params)) > 0
        self._attr_entity_registry_enabled_default = enabled
        self._attr_entity_registry_visible_default = enabled
        self._attr_available = enabled
        self._shown_offline = False
        self.__attributes_mapping: dict[str, tuple[JSONPath, str]] = {}
        self.__attrs = OrderedDict[str, Any]()
        if diagnostic is not None:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC if diagnostic else None

    def attr(self, mqtt_key: str, title: str, default: Any) -> Self:
        self.__attributes_mapping[mqtt_key] = (jp.parse(self._adopt_json_key(mqtt_key)), title)
        self.__attrs[title] = default
        return self

    def _adopt_json_key(self, key: str):
        if self._device.flat_json():
            return "'" + key + "'"
        else:
            return key

    @property
    def mqtt_key(self):
        return self.__mqtt_key

    @property
    def auto_enable(self):
        return self._auto_enable

    @property
    def enabled_default(self):
        return self._attr_entity_registry_enabled_default

    @property
    def available(self) -> bool:
        # CoordinatorEntity only looks at the coordinator, which never fails here,
        # so without this the entity's own availability was never shown
        return (
            CoordinatorEntity.available.fget(self)  # type: ignore[attr-defined]
            and self._attr_available
            and not self._device.status_tracker.is_offline
        )

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        # d = self._device.data.params_observable().subscribe(self._updated)
        # self.async_on_remove(d.dispose)

    def _handle_coordinator_update(self) -> None:
        if self.coordinator.data.changed:
            self._updated(self.coordinator.data.data_holder.params)
        elif self._device.status_tracker.is_offline:
            # Reset first, so the value the entity comes back with is not a stale reading
            if (
                self._device.device_data.options.reset_sensors_on_offline
                and isinstance(self, BaseSensorEntity)
                and self._attr_default_value is not None
            ):
                self._mqtt_key_expr.update(self.coordinator.data.data_holder.params, self._attr_default_value)
                self._updated(self.coordinator.data.data_holder.params)
        # A device that is off reports nothing: show that rather than its last value
        offline = self._device.status_tracker.is_offline
        if offline != self._shown_offline:
            self._shown_offline = offline
            self.schedule_update_ha_state()

    def _updated(self, data: dict[str, Any]):
        # update attributes
        for key_expr, title in self.__attributes_mapping.values():
            attr_values = key_expr.find(data)
            if len(attr_values) == 1:
                self.__attrs[title] = attr_values[0].value
            elif len(attr_values) > 1 and self._multiple_value_sum:
                total = attr_values[0].value
                for v in attr_values[1:]:
                    total += v.value
                self.__attrs[title] = total

        # update value
        values = self._mqtt_key_expr.find(data)
        if len(values) == 1 or (len(values) > 1 and self._multiple_value_sum):
            self._attr_available = True
            if self._auto_enable:
                self._attr_entity_registry_enabled_default = True
                self._attr_entity_registry_visible_default = True

            total = values[0].value
            if len(values) > 1 and self._multiple_value_sum:
                for v in values[1:]:
                    total += v.value
            if self._update_value(total):
                self.schedule_update_ha_state()

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        return self.__attrs

    def _update_value(self, val: Any) -> bool:
        return False

    # This allows summing the multiple values found by a jsonpath expression that returns multiple matches
    # Specifically useful for multiple circuits being combined into a single entity in the Smart Home Panels
    def with_multiple_value_sum(self) -> EcoFlowDictEntity:
        self._multiple_value_sum = True
        return self

    def multiple_value_sum_enabled(self) -> bool:
        return self._multiple_value_sum


class EcoFlowBaseCommandEntity[CommandArg](EcoFlowDictEntity, RestoreEntity):
    def __init__(
        self,
        client: EcoflowApiClient,
        device: BaseDevice,
        mqtt_key: str,
        title: str,
        command: Callable[[CommandArg], dict[str, Any] | Message]
        | Callable[[CommandArg, dict[str, Any]], dict[str, Any] | Message]
        | None,
        enabled: bool = True,
        auto_enable: bool = False,
    ):
        super().__init__(client, device, mqtt_key, title, enabled, auto_enable)
        self._command = command
        self._pending: PendingWrites | None = None
        # the value saved at the last shutdown, until the device reports one
        self._restored: Any = MISSING

    def command_dict(self, value: CommandArg) -> dict[str, Any] | Message:
        if self._command:
            p_count = len(inspect.signature(self._command).parameters)
            if p_count == 1:
                command_1 = cast(Callable[[CommandArg], dict[str, Any] | Message], self._command)
                return command_1(value)
            elif p_count == 2:
                command_2 = cast(
                    Callable[[CommandArg, dict[str, Any]], dict[str, Any] | Message],
                    self._command,
                )
                return command_2(value, self._device.data.params)
            raise ValueError("Incompatible command signature")
        raise ValueError("Command not found")

    def send_set_message(self, target_value: Any, command: dict | Message):
        if self._pending is not None:
            if not self._device.status_tracker.has_recent_data:
                self._pending.put(self.mqtt_key, target_value, self._known_value())
                self.pending_changed()
                return
            self._pending.discard(self.mqtt_key)
        self._client.send_set_message(self._device.device_info.sn, {self._mqtt_key_adopted: target_value}, command)

    def with_pending_writes(self) -> Self:
        """While the device is offline, hold writes and apply them once it reports again."""
        pending = self._device.pending_writes
        if pending is None:
            raise ValueError(f"{self._device.device_info.sn} keeps no pending writes")
        self._pending = pending
        pending.register(self.mqtt_key, self)
        if (write := pending.get(self.mqtt_key)) is not None:
            # restored after a restart, before the entity is added
            self._update_value(write.value)
        return self

    # PendingTarget
    def apply_pending(self, value: Any) -> None:
        self._client.send_set_message(
            self._device.device_info.sn, {self._mqtt_key_adopted: value}, self.command_dict(value)
        )

    def reported_in(self, params: dict[str, Any]) -> Any:
        values = self._mqtt_key_expr.find(params)
        return values[0].value if len(values) == 1 else MISSING

    def pending_changed(self) -> None:
        """Show the value held for the device, or what it reports once nothing is held any more."""
        write = self._pending.get(self.mqtt_key) if self._pending is not None else None
        value = write.value if write is not None else self._known_value()
        if value is not MISSING:
            self._update_value(value)
        if self.hass is not None:
            self.schedule_update_ha_state()

    @property
    def available(self) -> bool:
        if self._pending is None:
            return super().available
        # a setting waits for the device: it stays usable while the device is off
        has_value = self._pending.get(self.mqtt_key) is not None or self._known_value() is not MISSING
        return CoordinatorEntity.available.fget(self) and has_value  # type: ignore[attr-defined]

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        if self._pending is None:
            return super().extra_state_attributes
        write = self._pending.get(self.mqtt_key)
        pending = (
            None
            if write is None
            else {
                "value": write.value,
                "requested_at": write.requested_at.isoformat(),
                "expires_at": write.expires_at.isoformat(),
            }
        )
        return {**(super().extra_state_attributes or {}), ATTR_PENDING: pending}

    def _updated(self, data: dict[str, Any]):
        super()._updated(data)
        if self._pending is not None and (write := self._pending.get(self.mqtt_key)) is not None:
            # a report from before the write is applied must not hide the value waiting for the device
            if self._update_value(write.value):
                self.schedule_update_ha_state()

    def _handle_coordinator_update(self) -> None:
        if self._pending is not None:
            self._pending.expire()
        super()._handle_coordinator_update()

    def _known_value(self) -> Any:
        reported = self.reported_in(self._device.data.params)
        return reported if reported is not MISSING else self._restored

    def _value_from_state(self, state: str) -> Any:
        """The device value a saved state stands for, or MISSING."""
        return MISSING

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._pending is None or self._known_value() is not MISSING:
            return
        # Home Assistant started while the device is off: show the setting saved at the last
        # shutdown, so it can still be changed before the device reports it again
        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        value = self._value_from_state(last_state.state)
        if value is MISSING:
            return
        self._restored = value
        if self._pending.get(self.mqtt_key) is None:
            self._update_value(value)


class BaseNumberEntity(NumberEntity, EcoFlowBaseCommandEntity[int]):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        client: EcoflowApiClient,
        device: BaseDevice,
        mqtt_key: str,
        title: str,
        min_value: int,
        max_value: int,
        command: Callable[[int], dict[str, Any] | Message]
        | Callable[[int, dict[str, Any]], dict[str, Any] | Message]
        | None,
        enabled: bool = True,
        auto_enable: bool = False,
    ):
        super().__init__(client, device, mqtt_key, title, command, enabled, auto_enable)
        self._attr_native_max_value = max_value
        self._attr_native_min_value = min_value

    def _value_from_state(self, state: str) -> Any:
        try:
            value = float(state)
        except ValueError:
            return MISSING
        return int(value) if value.is_integer() else value

    def _update_value(self, val: Any) -> bool:
        if self._attr_native_value != val:
            self._attr_native_value = val
            return True
        else:
            return False


class BaseSensorEntity(SensorEntity, EcoFlowDictEntity):  # type: ignore[misc]
    _attr_default_value: Any = None

    def _update_value(self, val: Any) -> bool:
        if self._attr_native_value != val:
            self._attr_native_value = val
            return True
        else:
            return False


class BaseSwitchEntity[CommandArg](SwitchEntity, EcoFlowBaseCommandEntity[CommandArg]):
    pass


class BaseSelectEntity[CommandArg](SelectEntity, EcoFlowBaseCommandEntity[CommandArg]):
    pass


class BaseButtonEntity[CommandArg](ButtonEntity, EcoFlowBaseCommandEntity[CommandArg]):
    pass

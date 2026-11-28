"""Settings written while a device is offline, kept until it reports again and then applied.

The EcoFlow cloud keeps no pending setting: a write to an offline device is accepted and dropped. So the
integration holds it, saved across restarts, and sends it once the device is back. A write counts as
applied when the device reports the new value; it is resent if not, and dropped after a few attempts or
once it is too old to still mean what it meant.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt

if TYPE_CHECKING:
    from . import BaseDevice

_LOGGER = logging.getLogger(__name__)

EXPIRY = timedelta(hours=12)
# Settings come back in the device's full report, about every two minutes
RETRY_AFTER = timedelta(seconds=150)
MAX_ATTEMPTS = 3

MISSING: Any = object()


class PendingTarget(Protocol):
    """The entity that owns a setting: it builds the command and reads what the device reports."""

    def apply_pending(self, value: Any) -> None: ...

    def reported_in(self, params: dict[str, Any]) -> Any: ...

    def pending_changed(self) -> None: ...


@dataclass
class PendingWrite:
    value: Any
    requested_at: datetime
    attempts: int = 0
    sent_at: datetime | None = None

    @property
    def expires_at(self) -> datetime:
        return self.requested_at + EXPIRY

    def expired(self, now: datetime) -> bool:
        return now >= self.expires_at


class PendingWrites:
    def __init__(self, device: BaseDevice):
        self._device = device
        self._writes: dict[str, PendingWrite] = {}
        self._targets: dict[str, PendingTarget] = {}
        self._lock = threading.RLock()
        self._hass: HomeAssistant | None = None
        self._store: Store[dict[str, Any]] | None = None
        device.data.add_params_listener(self._on_params)

    def configure(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store = Store(hass, 1, f"ecoflow_cloud.{self._device.device_info.sn}.pending_writes")

    async def async_load(self) -> None:
        if self._store is None:
            return
        data = await self._store.async_load() or {}
        now = dt.utcnow()
        with self._lock:
            for key, saved in data.items():
                requested_at = dt.parse_datetime(saved.get("requested_at", ""))
                if requested_at is None:
                    continue
                write = PendingWrite(saved.get("value"), requested_at)
                if write.expired(now):
                    self._warn_dropped(key, write, "it expired")
                    continue
                self._writes[key] = write
        if len(self._writes) != len(data):
            self._save()

    def register(self, key: str, target: PendingTarget) -> None:
        self._targets[key] = target

    def get(self, key: str) -> PendingWrite | None:
        with self._lock:
            return self._writes.get(key)

    def put(self, key: str, value: Any, reported: Any = MISSING) -> None:
        """Hold a write for later; writing back what the device reports cancels the one held."""
        with self._lock:
            if reported is not MISSING and reported == value:
                if self._writes.pop(key, None) is None:
                    return
            else:
                self._writes[key] = PendingWrite(value, dt.utcnow())
        self._save()

    def discard(self, key: str) -> None:
        with self._lock:
            if self._writes.pop(key, None) is None:
                return
        self._save()

    def expire(self) -> None:
        now = dt.utcnow()
        with self._lock:
            expired = [key for key, write in self._writes.items() if write.expired(now)]
            for key in expired:
                self._drop(key, "it expired")
        if expired:
            self._save()

    def _on_params(self, params: dict[str, Any]) -> None:
        # A report only marks the device online after its listeners ran, so the first one after a
        # reconnect is skipped: the next comes seconds later from a device that is surely up.
        if not self._writes or not self._device.status_tracker.is_online:
            return
        now = dt.utcnow()
        changed = False
        with self._lock:
            for key, write in list(self._writes.items()):
                target = self._targets.get(key)
                if target is None:
                    continue
                if write.expired(now):
                    self._drop(key, "it expired")
                    changed = True
                    continue
                reported = target.reported_in(params)
                if reported is MISSING:
                    # only a report carrying the setting tells it is up to date, along with the
                    # settings sent with it (max and min charge go together)
                    continue
                if write.sent_at is not None:
                    if reported == write.value:
                        del self._writes[key]
                        target.pending_changed()
                        changed = True
                        continue
                    if now - write.sent_at < RETRY_AFTER:
                        continue
                    if write.attempts >= MAX_ATTEMPTS:
                        self._drop(key, f"the device did not apply it after {write.attempts} attempts")
                        changed = True
                        continue
                write.attempts += 1
                write.sent_at = now
                target.apply_pending(write.value)
        if changed:
            self._save()

    def _drop(self, key: str, reason: str) -> None:
        write = self._writes.pop(key)
        self._warn_dropped(key, write, reason)
        if (target := self._targets.get(key)) is not None:
            target.pending_changed()

    def _warn_dropped(self, key: str, write: PendingWrite, reason: str) -> None:
        _LOGGER.warning(
            "%s: dropped the %s = %s written at %s while offline: %s",
            self._device.device_info.name,
            key,
            write.value,
            write.requested_at.isoformat(),
            reason,
        )

    def _snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                key: {"value": write.value, "requested_at": write.requested_at.isoformat()}
                for key, write in self._writes.items()
            }

    def _save(self) -> None:
        if self._hass is None or self._store is None:
            return
        # writes come from the MQTT thread and the executor as well as the event loop
        self._hass.add_job(self._store.async_save, self._snapshot())

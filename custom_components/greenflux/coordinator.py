"""Data coordinators for GreenFlux."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.storage import Store

from .api import (
    GreenFluxApiClient,
    GreenFluxAuthError,
    GreenFluxError,
    GreenFluxRateLimitError,
)
from .compat import update_failed
from .const import (
    CONF_METER_POLL_SECONDS,
    CONF_NOTIFICATION_POLL_SECONDS,
    CONF_API_TOKEN,
    DOMAIN,
    INITIAL_NOTIFICATION_LOOKBACK,
    METER_VALUE_DELAY,
    METER_VALUE_INITIAL_LOOKBACK,
    METER_VALUE_OVERLAP,
    NAME,
    NOTIFICATION_OVERLAP,
    NOTIFICATION_UPDATE_INTERVAL,
    STATION_UPDATE_INTERVAL,
)
from .models import (
    GreenFluxStation,
    SocketRuntimeState,
    apply_meter_values,
    apply_notifications,
    normalize_station,
    station_id,
)
from .setup_cache import cache_key

_LOGGER = logging.getLogger(__name__)


class GreenFluxStationCoordinator(
    DataUpdateCoordinator[dict[str, GreenFluxStation]]
):
    """Cache configured charge stations and sync changes hourly."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: GreenFluxApiClient,
        charger_ids: set[str],
        *,
        push: bool = False,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{NAME} charge stations",
            update_interval=None if push else STATION_UPDATE_INTERVAL,
        )
        self.api = api
        self.charger_ids = charger_ids
        self._push = push
        self._store = Store(
            hass, 1, f"{DOMAIN}.stations.{config_entry.entry_id}",
            private=True,
            serialize_in_event_loop=False,
        )
        self._cache_key = cache_key(api.api_url, config_entry.data[CONF_API_TOKEN])
        self._last_sync: datetime | None = None
        self._push_snapshot_at: datetime | None = None

    def normalize_snapshot(
        self, raw_stations: list[dict[str, Any]], full: bool = True
    ) -> dict[str, GreenFluxStation]:
        """Normalize only configured stations."""
        stations: dict[str, GreenFluxStation] = {}
        for raw in raw_stations:
            if station_id(raw) not in self.charger_ids:
                continue
            try:
                station = normalize_station(raw)
            except ValueError:
                _LOGGER.debug("Ignoring a GreenFlux charge station without a usable ID")
                continue
            stations[station.charger_id] = station
        missing = self.charger_ids - stations.keys()
        if full and missing:
            _LOGGER.warning(
                "Configured GreenFlux charge stations not present in bulk response: %s",
                ", ".join(sorted(missing)),
            )
        _LOGGER.debug(
            "Loaded %d configured GreenFlux charge stations from %d API records",
            len(stations),
            len(raw_stations),
        )
        return stations

    async def async_restore_cache(self, staged: list[dict[str, Any]] | None) -> bool:
        """Restore configured stations from disk and staged setup responses."""
        if not self.charger_ids:
            await self._store.async_remove()
            self.async_set_updated_data({})
            return True
        saved = await self._store.async_load()
        if (
            not isinstance(saved, dict)
            or saved.get("key", saved.get("credentials")) != self._cache_key
        ):
            saved = {}
        stored = saved.get("stations", {})
        if not isinstance(stored, dict):
            stored = {}
        records = {
            charger_id: raw for charger_id, raw in stored.items()
            if charger_id in self.charger_ids and isinstance(raw, dict)
        }
        staged_ids = set()
        for raw in staged or []:
            charger_id = station_id(raw)
            if charger_id in self.charger_ids:
                records[charger_id] = raw
                staged_ids.add(charger_id)
        if set(records) != self.charger_ids:
            return False
        try:
            self._last_sync = datetime.fromisoformat(saved["last_sync"])
        except (KeyError, TypeError, ValueError):
            self._last_sync = (
                datetime.now(timezone.utc) if staged_ids == self.charger_ids else None
            )
        if (
            self._last_sync is None or self._last_sync.tzinfo is None
            or self._last_sync > datetime.now(timezone.utc)
        ):
            return False
        stations = await self.hass.async_add_executor_job(
            self.normalize_snapshot, list(records.values())
        )
        if set(stations) != self.charger_ids:
            return False
        self.async_set_updated_data(stations)
        await self._save_cache(stations)
        return True

    async def _save_cache(self, stations: dict[str, GreenFluxStation]) -> None:
        """Persist only configured stations and the last successful sync."""
        await self._store.async_save(self._cache_data(stations))

    def _cache_data(self, stations: dict[str, GreenFluxStation]) -> dict[str, Any]:
        return {
            "key": self._cache_key,
            "last_sync": self._last_sync.isoformat() if self._last_sync else None,
            "stations": {
                charger_id: dict(station.raw) for charger_id, station in stations.items()
            },
        }

    async def async_apply_stations(self, records: list[dict[str, Any]], timestamp: datetime) -> None:
        """Apply a complete station snapshot for the registered entry."""
        stations = await self.hass.async_add_executor_job(self.normalize_snapshot, records)
        if self._push_snapshot_at is not None and timestamp <= self._push_snapshot_at:
            return
        self._push_snapshot_at = timestamp
        self._last_sync = timestamp
        self.async_set_updated_data(stations)
        self._store.async_delay_save(lambda: self._cache_data(stations), 5)

    async def _async_update_data(self) -> dict[str, GreenFluxStation]:
        if self._push:
            return self.data or {}
        if not self.charger_ids:
            return {}
        started = datetime.now(timezone.utc)
        date_from = self._last_sync - timedelta(minutes=5) if self._last_sync else None
        try:
            raw_stations = await self.api.async_get_charge_stations(date_from=date_from)
            changed = await self.hass.async_add_executor_job(
                self.normalize_snapshot, raw_stations, date_from is None
            )
        except GreenFluxAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GreenFluxRateLimitError as err:
            raise update_failed(str(err), err.retry_after) from err
        except GreenFluxError as err:
            raise UpdateFailed(str(err)) from err
        stations = dict(self.data or {}) if date_from else {}
        stations.update(changed)
        stations = {
            charger_id: station for charger_id, station in stations.items()
            if charger_id in self.charger_ids
        }
        self._last_sync = started
        await self._save_cache(stations)
        return stations

@dataclass(slots=True)
class NotificationData:
    """Derived fast-changing socket state."""

    states: dict[tuple[str, str], SocketRuntimeState] = field(default_factory=dict)
    last_query_end: datetime | None = None
    last_meter_query_end: datetime | None = None


class GreenFluxNotificationCoordinator(DataUpdateCoordinator[NotificationData]):
    """Track one live feed independently of the other."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: GreenFluxApiClient,
        station_coordinator: GreenFluxStationCoordinator,
        state: NotificationData,
        *,
        meters: bool = False,
        push: bool = False,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{NAME} {'meter values' if meters else 'notifications'}",
            update_interval=None if push else timedelta(seconds=config_entry.options.get(
                CONF_METER_POLL_SECONDS if meters else CONF_NOTIFICATION_POLL_SECONDS,
                NOTIFICATION_UPDATE_INTERVAL.total_seconds(),
            )),
        )
        self.api = api
        self.station_coordinator = station_coordinator
        self._state = state
        self._meters = meters
        self._push = push
        self.last_received: datetime | None = None

    def async_apply_records(self, records: list[dict[str, Any]]) -> None:
        """Apply upstream data shared by polling and push."""
        sockets = {
            charger_id: station.sockets
            for charger_id, station in (self.station_coordinator.data or {}).items()
        }
        apply = apply_meter_values if self._meters else apply_notifications
        apply(records, self._state.states, sockets)
        self.last_received = datetime.now(timezone.utc)

    async def _async_update_data(self) -> NotificationData:
        if self._push or not self.station_coordinator.data:
            return self._state

        now = datetime.now(timezone.utc)
        try:
            if self._meters:
                end = now - METER_VALUE_DELAY
                last = self._state.last_meter_query_end
                start = last - METER_VALUE_OVERLAP if last else end - METER_VALUE_INITIAL_LOOKBACK
                records = await self.api.async_get_meter_values(max(start, end - timedelta(hours=71)), end)
                self._state.last_meter_query_end = end
            else:
                last = self._state.last_query_end
                start = last - NOTIFICATION_OVERLAP if last else now - INITIAL_NOTIFICATION_LOOKBACK
                records = await self.api.async_get_charge_station_notifications(
                    max(start, now - INITIAL_NOTIFICATION_LOOKBACK), now
                )
                self._state.last_query_end = now
        except GreenFluxAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GreenFluxRateLimitError as err:
            raise update_failed(str(err), err.retry_after) from err
        except GreenFluxError as err:
            raise UpdateFailed(str(err)) from err

        self.async_apply_records(records)
        return self._state

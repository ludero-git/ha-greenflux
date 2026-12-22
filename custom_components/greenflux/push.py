"""Home Assistant transport for a local GreenFlux event producer."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, POWER_MAX_AGE
from .models import (
    GreenFluxStation, SocketRuntimeState, apply_location_status, apply_meter_values,
    apply_notifications, apply_session_update,
)

if TYPE_CHECKING:
    from . import GreenFluxConfigEntry

_REGISTRY = f"{DOMAIN}_push_entries"
_MAX_RECORDS = 10000
_TRANSPORT_TIMEOUT = timedelta(minutes=5)


class GreenFluxRegistryView(HomeAssistantView):
    """Expose requested chargers and local delivery IDs to a Core admin."""

    url = "/api/greenflux/registry"
    name = "api:greenflux:registry"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        hass = request.app[KEY_HASS]
        return self.json({"entries": list(hass.data.get(_REGISTRY, {}).values())})


@callback
def async_register_push(hass: HomeAssistant, entry: GreenFluxConfigEntry) -> None:
    """Register one local-only inbox and expire stale power on quiet feeds."""
    runtime = entry.runtime_data
    registry = hass.data.setdefault(_REGISTRY, {})
    webhook_id = webhook.async_generate_id()
    issue_id = f"push_{entry.entry_id}"
    lock = asyncio.Lock()
    ready_at = last_contact = datetime.now(timezone.utc)
    shadow_stations: dict[str, GreenFluxStation] = {}
    shadow_states: dict[tuple[str, str], SocketRuntimeState] = {}
    shadow_snapshot_at: datetime | None = None

    def record_event(event_type: str) -> None:
        nonlocal last_contact
        last_contact = datetime.now(timezone.utc)
        counts = runtime.push_diagnostics.setdefault("events", {})
        counts[event_type] = counts.get(event_type, 0) + 1
        runtime.push_diagnostics["last_received"] = last_contact.isoformat()

    def compare(now: datetime) -> None:
        actual = runtime.notification_coordinator.data.states
        status_compared = status_different = meter_compared = 0
        differences = []
        for key in actual.keys() & shadow_states.keys():
            polled = actual[key]
            shadow = shadow_states[key]
            if polled.charging_state != "unknown" and shadow.charging_state != "unknown":
                status_compared += 1
                status_different += polled.charging_state != shadow.charging_state
            power = polled.power(now, POWER_MAX_AGE)
            shadow_power = shadow.power(now, POWER_MAX_AGE)
            if power is not None and shadow_power is not None and polled.power_updated_at == shadow.power_updated_at:
                meter_compared += 1
                differences.append(abs(power - shadow_power))
        runtime.push_diagnostics["comparison"] = {
            "status_compared": status_compared, "status_different": status_different,
            "meter_compared_at_same_sample_time": meter_compared,
            "largest_power_difference_w": max(differences, default=None),
        }

    async def handle(
        _hass: HomeAssistant, _webhook_id: str, request: web.Request
    ) -> web.Response:
        nonlocal shadow_stations, shadow_snapshot_at
        try:
            event = await request.json()
        except (ValueError, web.HTTPBadRequest):
            return web.json_response({"accepted": False}, status=400)
        if not isinstance(event, dict):
            return web.json_response({"accepted": False}, status=400)
        event_type = event.get("type")
        if not isinstance(event_type, str):
            return web.json_response({"accepted": False}, status=400)
        data = event.get("data")
        if event_type == "heartbeat":
            record_event(event_type)
            return web.json_response({"accepted": True})
        if isinstance(data, dict):
            data = [data]
        if (
            not isinstance(data, list) or len(data) > _MAX_RECORDS
            or not all(isinstance(record, dict) for record in data)
        ):
            return web.json_response({"accepted": False}, status=400)

        async with lock:
            if event_type == "stations":
                try:
                    timestamp = datetime.fromisoformat(event.get("timestamp"))
                except (TypeError, ValueError):
                    return web.json_response({"accepted": False}, status=400)
                if timestamp.tzinfo is None or timestamp > datetime.now(timezone.utc) + timedelta(minutes=1):
                    return web.json_response({"accepted": False}, status=400)
                if runtime.push:
                    await runtime.station_coordinator.async_apply_stations(data, timestamp)
                elif shadow_snapshot_at is None or timestamp > shadow_snapshot_at:
                    shadow_stations = await hass.async_add_executor_job(
                        runtime.station_coordinator.normalize_snapshot, data
                    )
                    shadow_snapshot_at = timestamp
            elif not runtime.push:
                if not shadow_stations and data:
                    return web.json_response({"accepted": False}, status=409)
                if event_type in {"notification", "metervalues"}:
                    sockets = {key: station.sockets for key, station in shadow_stations.items()}
                    apply = apply_meter_values if event_type == "metervalues" else apply_notifications
                    apply(data, shadow_states, sockets)
                elif event_type in {"session", "location"}:
                    apply = apply_session_update if event_type == "session" else apply_location_status
                    for record in data:
                        apply(record, shadow_states, shadow_stations)
                else:
                    return web.json_response({"accepted": False}, status=400)
            elif event_type in {"notification", "metervalues"}:
                coordinator = runtime.meter_coordinator if event_type == "metervalues" else runtime.notification_coordinator
                if not runtime.station_coordinator.data and data:
                    return web.json_response({"accepted": False}, status=409)
                coordinator.async_apply_records(data)
                coordinator.async_set_updated_data(coordinator.data)
            elif event_type in {"session", "location"}:
                stations = runtime.station_coordinator.data or {}
                if not stations and data:
                    return web.json_response({"accepted": False}, status=409)
                coordinator = runtime.notification_coordinator
                apply = apply_session_update if event_type == "session" else apply_location_status
                for record in data:
                    apply(record, coordinator.data.states, stations)
                coordinator.async_set_updated_data(coordinator.data)
            else:
                return web.json_response({"accepted": False}, status=400)
            record_event(event_type)
        return web.json_response({"accepted": True})

    @callback
    def check_freshness(now: datetime) -> None:
        if not runtime.push:
            compare(now)
            return
        runtime.meter_coordinator.async_update_listeners()
        stations = runtime.station_coordinator.data or {}
        missing_stations = runtime.station_coordinator.charger_ids - stations.keys()
        if (
            now - last_contact > _TRANSPORT_TIMEOUT
            or (missing_stations and now - ready_at > _TRANSPORT_TIMEOUT)
            or any(
                _stale_while_charging(state, now)
                for state in runtime.notification_coordinator.data.states.values()
            )
        ):
            issue_registry.async_create_issue(
                hass, DOMAIN, issue_id,
                is_fixable=False, severity=issue_registry.IssueSeverity.WARNING,
                translation_key="push_data_stale",
                translation_placeholders={"entry": entry.title},
            )
        else:
            issue_registry.async_delete_issue(hass, DOMAIN, issue_id)

    @callback
    def unregister() -> None:
        webhook.async_unregister(hass, webhook_id)
        registry.pop(entry.entry_id, None)
        issue_registry.async_delete_issue(hass, DOMAIN, issue_id)
        hass.bus.async_fire("greenflux_registry_changed")

    webhook.async_register(
        hass, DOMAIN, entry.title, webhook_id, handle, local_only=True, allowed_methods=["POST"]
    )
    registry[entry.entry_id] = {
        "entry_id": entry.entry_id,
        "webhook_id": webhook_id,
        "charger_ids": sorted(runtime.station_coordinator.charger_ids),
        "api_url": runtime.api.api_url,
    }
    entry.async_on_unload(unregister)
    entry.async_on_unload(async_track_time_interval(hass, check_freshness, timedelta(seconds=30)))
    hass.bus.async_fire("greenflux_registry_changed")

def _stale_while_charging(state: SocketRuntimeState, now: datetime) -> bool:
    if state.charging_state != "charging":
        return False
    last_measurement = state.power_updated_at or state.started_at or state.status_at
    return last_measurement is None or now - last_measurement > POWER_MAX_AGE

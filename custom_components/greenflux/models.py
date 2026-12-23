"""GreenFlux response models and tolerant parsers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import re
from typing import Any

from .const import DEFAULT_STATUS, STATUS_OPTIONS

_LOGGER = logging.getLogger(__name__)

CHARGING_STATES = {
    "available": "available", "preparing": "preparing", "evconnected": "preparing",
    "charging": "charging", "suspendedev": "suspended_ev", "suspendedevse": "suspended_evse",
    "finishing": "finishing", "idle": "finishing", "reserved": "reserved",
    "unavailable": "unavailable", "inoperative": "unavailable", "faulted": "faulted",
    "outoforder": "faulted",
}


@dataclass(frozen=True, slots=True)
class GreenFluxSocket:
    """One physical connector/socket exposed by a charge station."""

    key: str
    ordinal: int
    evse_uid: str
    evse_id: str | None
    connector_id: str
    name: str
    status: str
    power_type: str | None
    voltage: float | None
    amperage: float | None
    max_power: float | None
    next_scheduled_status: str | None
    next_scheduled_start: datetime | None
    next_scheduled_end: datetime | None
    next_scheduled_message: str | None


@dataclass(frozen=True, slots=True)
class GreenFluxStation:
    """Normalized GreenFlux charge station."""

    charger_id: str
    location_id: str | None
    manufacturer: str | None
    model: str | None
    serial_number: str | None
    firmware_version: str | None
    ip_address: str | None
    maintenance_info: str | None
    next_scheduled_status: str | None
    next_scheduled_start: datetime | None
    next_scheduled_end: datetime | None
    next_scheduled_message: str | None
    status: str
    sockets: tuple[GreenFluxSocket, ...]
    raw: Mapping[str, Any] = field(repr=False)

    @property
    def meter_sample_interval(self) -> int | None:
        value = _number(_meter_setting(self.raw, "MeterValueSampleInterval"))
        if value is not None and math.isfinite(value) and value >= 0:
            return int(value)
        return None

    @property
    def meter_sampled_data(self) -> str | None:
        return _text(_meter_setting(self.raw, "MeterValuesSampledData"))


@dataclass(slots=True)
class SocketMeterState:
    """Measurements ordered independently by measurand and phase."""

    samples: dict[str, tuple[datetime, dict[str, float]]] = field(default_factory=dict)
    session_id: str | None = None
    session_at: datetime | None = None

    def aggregate(self, measurand: str) -> float | None:
        sample = self.samples.get(measurand)
        if sample is None:
            return None
        values = sample[1]
        if "" in values:
            return values[""]
        if measurand in {"poweractiveimport", "energyactiveimportregister", "poweroffered"}:
            return sum(values.values())
        return None


@dataclass(slots=True)
class SocketRuntimeState:
    """Fast-changing state derived from ChargeStation Notifications."""

    tag_id: str | None = None
    last_tag_id: str | None = None
    transaction_id: str | None = None
    notification_session_id: str | None = None
    status: str | None = None
    ocpp_status: str | None = None
    transaction_charging_state: str | None = None
    state_of_charge: float | None = None
    started_at: datetime | None = None
    stopped_at: datetime | None = None
    stopped_session_id: str | None = None
    status_at: datetime | None = None
    ocpi_status_at: datetime | None = None
    ocpi_status: str | None = None
    ocpi_session_at: datetime | None = None
    ocpi_session_id: str | None = None
    session_energy_kwh: float | None = None
    ocpi_soc: float | None = None
    transaction_at: datetime | None = None
    updated_at: datetime | None = None
    meter: SocketMeterState = field(default_factory=SocketMeterState)

    @property
    def charging_state(self) -> str:
        status = _norm(self.ocpp_status or "")
        if status in {"", "occupied"}:
            status = self.transaction_charging_state or status
        ocpp_time = max(filter(None, (self.status_at, self.transaction_at)), default=None)
        if self.ocpi_status_at and (
            not status or ocpp_time is None or self.ocpi_status_at - ocpp_time > timedelta(minutes=5)
        ):
            status = _norm(self.ocpi_status or "")
        return CHARGING_STATES.get(status, "unknown")

    @property
    def live_status(self) -> str | None:
        if self.ocpi_status and (
            self.status_at is None
            or self.ocpi_status_at - self.status_at > timedelta(minutes=5)
        ):
            return normalize_status(self.ocpi_status)
        return self.status

    @property
    def reported_soc(self) -> float | None:
        if self.charging_state == "available":
            measured = self.meter.samples.get("soc")
            if self.status_at is not None and (
                (measured is None or measured[0] <= self.status_at)
                and (self.started_at is None or self.started_at <= self.status_at)
            ):
                return None
            if self.status_at is None:
                return None
        measured = self.meter.samples.get("soc")
        if measured and (self.stopped_at is None or measured[0] > self.stopped_at) and (
            self.transaction_at is None or measured[0] >= self.transaction_at
            or self.state_of_charge is None
        ):
            return self.meter.aggregate("soc")
        if self.state_of_charge is not None:
            return self.state_of_charge
        return self.ocpi_soc if self.ocpi_session_id else None

    @property
    def session_id(self) -> str | None:
        if self.meter.session_at and self.meter.session_id != self.stopped_session_id and (
            self.stopped_at is None or self.meter.session_at > self.stopped_at
        ) and (self.started_at is None or self.meter.session_at >= self.started_at):
            return self.notification_session_id or self.meter.session_id
        if self.notification_session_id:
            return self.notification_session_id
        if self.stopped_at is None or (self.ocpi_session_at and self.ocpi_session_at > self.stopped_at):
            return self.ocpi_session_id
        return None

    def stop(self, timestamp: datetime) -> None:
        """Close the transaction without erasing a newer MeterValue session."""
        if self.stopped_at != timestamp:
            self.stopped_session_id = self.notification_session_id or (
                self.meter.session_id if self.meter.session_at and self.meter.session_at <= timestamp else None
            ) or (
                self.ocpi_session_id if self.ocpi_session_at and self.ocpi_session_at <= timestamp else None
            )
        self.tag_id = None
        self.transaction_id = None
        self.notification_session_id = None
        self.state_of_charge = None
        self.transaction_charging_state = None
        self.stopped_at = self.transaction_at = timestamp

    @property
    def energy_kwh(self) -> float | None:
        return self.meter.aggregate("energyactiveimportregister")

    @property
    def power_updated_at(self) -> datetime | None:
        sample = self.meter.samples.get("poweractiveimport")
        return sample[0] if sample else None

    @property
    def meter_updated_at(self) -> datetime | None:
        return max((sample[0] for sample in self.meter.samples.values()), default=None)

    def power(self, now: datetime, max_age: timedelta) -> float | None:
        """Return a fresh reading or a zero inferred from a stop or idle status."""
        measured_at = self.power_updated_at
        if self.stopped_at is not None and (
            self.started_at is None or self.started_at <= self.stopped_at
        ) and (measured_at is None or measured_at <= self.stopped_at):
            if self.charging_state == "charging" and self.status_at and self.status_at > self.stopped_at:
                return None
            return 0.0
        status_time = self.status_at
        if self.ocpi_status_at and (
            status_time is None or self.ocpi_status_at - status_time > timedelta(minutes=5)
        ):
            status_time = self.ocpi_status_at
        if self.charging_state not in {"charging", "unknown"} and status_time is not None and (
            (measured_at is None or measured_at <= status_time)
            and (self.started_at is None or self.started_at <= status_time)
        ):
            return 0.0
        if measured_at is None or now - measured_at > max_age:
            return None
        if self.started_at is not None and measured_at < self.started_at:
            return None
        return self.meter.aggregate("poweractiveimport")


def station_id(raw: Mapping[str, Any]) -> str | None:
    """Read the station ID without normalizing its connectors."""
    return _text(
        _pick(raw, "charge_station_id", "chargeStationId", "chargestation_id", "id")
    )


def normalize_station(raw: Mapping[str, Any]) -> GreenFluxStation:
    """Normalize a charge station object without assuming casing conventions."""
    charger_id = station_id(raw)
    if not charger_id:
        raise ValueError("Charge station object does not contain an ID")

    location_id = _text(
        _pick(raw, "location_id", "locationId", "charge_location_id", "chargeLocationId")
    )
    manufacturer = _metadata_text(
        raw,
        "manufacturer",
        "vendor",
        "charge_point_vendor",
        "chargePointVendor",
        "brand",
    )
    model = _metadata_text(raw, "model", "charge_point_model", "chargePointModel")
    serial_number = _metadata_text(
        raw,
        "serial_number",
        "serialNumber",
        "charge_point_serial_number",
        "chargePointSerialNumber",
    )
    firmware_version = _metadata_text(
        raw,
        "firmware_version",
        "firmwareVersion",
        "firmware",
        "software_version",
        "softwareVersion",
    )
    ip_address = _metadata_text(
        raw, "client_ip_address", "clientIpAddress", "ip_address", "ipAddress", "ip"
    )
    station_status = normalize_status(_pick(raw, "status", "state"))
    maintenance_info = _metadata_text(raw, "maintenance_info", "maintenanceInfo")
    (
        station_scheduled_status,
        station_scheduled_start,
        station_scheduled_end,
        station_scheduled_message,
    ) = _next_status_schedule(raw)

    sockets: list[GreenFluxSocket] = []
    evses = _mapping_list(_pick(raw, "evses", "EVSEs", "evse"))
    for evse_index, evse in enumerate(evses, start=1):
        evse_uid = _text(
            _pick(evse, "uid", "evse_uid", "evseUid", "evse_id", "evseId", "id")
        ) or str(evse_index)
        evse_id = _text(_pick(evse, "evse_id", "evseId", "ocpp_evse_id", "id"))
        evse_status = normalize_status(_pick(evse, "status", "state"))
        connectors = _mapping_list(_pick(evse, "connectors", "connector"))
        if not connectors:
            connectors = [evse]

        for connector_index, connector in enumerate(connectors, start=1):
            connector_id = _text(
                _pick(connector, "connector_id", "connectorId", "id")
            ) or str(connector_index)
            status = normalize_status(_pick(connector, "status", "state"))
            if status == DEFAULT_STATUS:
                status = evse_status if evse_status != DEFAULT_STATUS else station_status
            power_type = _text(
                _first_non_none(
                    _pick(connector, "power_type", "powerType"),
                    _pick(evse, "power_type", "powerType"),
                )
            )
            voltage = _number(
                _first_non_none(
                    _pick(connector, "voltage", "max_voltage", "maxVoltage"),
                    _pick(evse, "voltage", "max_voltage", "maxVoltage"),
                )
            )
            amperage = _number(
                _first_non_none(
                    _pick(
                        connector,
                        "amperage",
                        "max_amperage",
                        "maxAmperage",
                        "max_current",
                        "maxCurrent",
                    ),
                    _pick(
                        evse,
                        "amperage",
                        "max_amperage",
                        "maxAmperage",
                        "max_current",
                        "maxCurrent",
                    ),
                )
            )
            max_power = _number(
                _first_non_none(
                    _pick(
                        connector,
                        "max_electric_power",
                        "maxElectricPower",
                        "max_power",
                        "maxPower",
                    ),
                    _pick(
                        evse,
                        "max_electric_power",
                        "maxElectricPower",
                        "max_power",
                        "maxPower",
                    ),
                )
            )
            schedule_source = connector
            if _pick(connector, "status_schedule", "statusSchedule") is None:
                schedule_source = evse
            (
                socket_scheduled_status,
                socket_scheduled_start,
                socket_scheduled_end,
                socket_scheduled_message,
            ) = _next_status_schedule(schedule_source)
            key = f"{evse_uid}:{connector_id}"
            sockets.append(
                GreenFluxSocket(
                    key=key,
                    ordinal=len(sockets) + 1,
                    evse_uid=evse_uid,
                    evse_id=evse_id,
                    connector_id=connector_id,
                    name=f"Socket {len(sockets) + 1}",
                    status=status,
                    power_type=power_type,
                    voltage=voltage,
                    amperage=amperage,
                    max_power=max_power,
                    next_scheduled_status=socket_scheduled_status,
                    next_scheduled_start=socket_scheduled_start,
                    next_scheduled_end=socket_scheduled_end,
                    next_scheduled_message=socket_scheduled_message,
                )
            )

    return GreenFluxStation(
        charger_id=charger_id,
        location_id=location_id,
        manufacturer=manufacturer,
        model=model,
        serial_number=serial_number,
        firmware_version=firmware_version,
        ip_address=ip_address,
        maintenance_info=maintenance_info,
        next_scheduled_status=station_scheduled_status,
        next_scheduled_start=station_scheduled_start,
        next_scheduled_end=station_scheduled_end,
        next_scheduled_message=station_scheduled_message,
        status=station_status,
        sockets=tuple(sockets),
        raw=raw,
    )


def apply_notifications(
    records: Iterable[Mapping[str, Any]],
    states: dict[tuple[str, str], SocketRuntimeState],
    station_sockets: Mapping[str, tuple[GreenFluxSocket, ...]],
) -> None:
    """Apply OCPP notifications to in-memory per-socket runtime state."""
    ordered = sorted(records, key=_notification_time)
    for record in ordered:
        charger_id = _text(
            _pick(record, "charge_station_id", "chargeStationId", "chargestation_id")
        )
        if not charger_id or charger_id not in station_sockets:
            continue

        action = _text(
            _pick(record, "message_action", "MessageName", "messageName")
        ) or ""
        action_key = action.casefold()
        payload = _payload(record)
        evse_uid = _text(
            _pick(record, "evse_id", "evseId", "evse_uid", "evseUid")
        ) or _text(_pick(payload, "evseId"))
        connector_id = _text(_pick(payload, "connector_id", "connectorId"))
        if not connector_id:
            evse_obj = _pick(payload, "evse", "Evse")
            if isinstance(evse_obj, Mapping):
                connector_id = _text(
                    _pick(evse_obj, "connector_id", "connectorId")
                )

        if isinstance(evse_obj := _pick(payload, "evse"), Mapping):
            evse_uid = evse_uid or _text(_pick(evse_obj, "id"))
        transaction_id = _transaction_id(payload)
        targets = _matching_socket_keys(
            station_sockets[charger_id], evse_uid, connector_id
        )
        if (
            (not targets or (not evse_uid and connector_id in {None, "0"}))
            and (action_key == "stoptransaction" or (
                action_key == "transactionevent" and _norm(_text(_pick(payload, "eventType")) or "") == "ended"
            ))
            and transaction_id is not None
        ):
            targets = [
                socket.key
                for socket in station_sockets[charger_id]
                if states.get((charger_id, socket.key), SocketRuntimeState()).transaction_id
                == transaction_id
            ]
        if not targets or (action_key == "statusnotification" and not evse_uid and connector_id is None):
            continue

        created = _notification_time(record)
        if created == datetime.min.replace(tzinfo=timezone.utc):
            continue
        if action_key in {"starttransaction", "transactionevent"} and (
            (not evse_uid and connector_id in {None, "0"} and not (
                action_key == "transactionevent" and transaction_id and
                _norm(_text(_pick(payload, "eventType")) or "") == "ended"
            )) or len(targets) != 1
        ):
            continue
        session_id = _text(_find_recursive(record, "session_id", "sessionId"))

        if action_key == "starttransaction":
            tag_id = _text(_pick(payload, "id_tag", "idTag", "tag_id", "tagId"))
            for key in targets:
                state = states.setdefault((charger_id, key), SocketRuntimeState())
                if state.transaction_at is not None and created <= state.transaction_at:
                    continue
                state.notification_session_id = None
                state.state_of_charge = None
                state.transaction_charging_state = None
                state.tag_id = None
                state.transaction_id = None
                state.transaction_at = created
                if tag_id:
                    state.tag_id = tag_id
                    state.last_tag_id = tag_id
                if transaction_id:
                    state.transaction_id = transaction_id
                if session_id:
                    state.notification_session_id = session_id
                state.started_at = created or state.started_at
                state.updated_at = max(state.updated_at or created, created)
            continue

        if action_key == "stoptransaction":
            for key in targets:
                state = states.setdefault((charger_id, key), SocketRuntimeState())
                if state.transaction_at is not None and created < state.transaction_at:
                    continue
                if transaction_id and state.transaction_id and transaction_id != state.transaction_id:
                    continue
                if not transaction_id and (len(targets) != 1 or (not evse_uid and connector_id in {None, "0"})):
                    continue
                state.stop(created)
                state.updated_at = max(state.updated_at or created, created)
            continue

        if action_key == "transactionevent":
            event_type = (
                _text(_pick(payload, "event_type", "eventType")) or ""
            ).casefold()
            token_obj = _pick(payload, "id_token", "idToken")
            state_of_charge = _state_of_charge(payload)
            tag_id = None
            if isinstance(token_obj, Mapping):
                tag_id = _text(_pick(token_obj, "id_token", "idToken", "uid"))
            for key in targets:
                state = states.setdefault((charger_id, key), SocketRuntimeState())
                if state.transaction_at is not None and created < state.transaction_at:
                    continue
                if event_type != "started" and transaction_id and state.transaction_id and transaction_id != state.transaction_id:
                    continue
                if event_type != "started" and state.stopped_at == created:
                    continue
                state.transaction_at = created
                if event_type == "ended":
                    state.stop(created)
                else:
                    if event_type == "started" and created != state.started_at:
                        state.tag_id = None
                        state.transaction_id = None
                        state.notification_session_id = None
                        state.state_of_charge = None
                        state.transaction_charging_state = None
                    transaction = _pick(payload, "transactionInfo")
                    if isinstance(transaction, Mapping):
                        charging_state = _text(_pick(transaction, "chargingState"))
                        if charging_state:
                            state.transaction_charging_state = _norm(charging_state)
                    if tag_id:
                        state.tag_id = tag_id
                        state.last_tag_id = tag_id
                    if transaction_id:
                        state.transaction_id = transaction_id
                    if session_id:
                        state.notification_session_id = session_id
                    if state_of_charge is not None:
                        state.state_of_charge = state_of_charge
                    if event_type == "started":
                        state.started_at = created or state.started_at
                state.updated_at = max(state.updated_at or created, created)
            continue

        if action_key == "statusnotification":
            raw_status = _text(_pick(payload, "status", "connector_status", "connectorStatus"))
            status = normalize_status(raw_status)
            for key in targets:
                state = states.setdefault((charger_id, key), SocketRuntimeState())
                if state.status_at is not None and created < state.status_at:
                    continue
                state.ocpp_status = raw_status
                state.status_at = created
                state.status = status
                state.updated_at = max(state.updated_at or created, created)



def apply_session_update(
    record: Mapping[str, Any],
    states: dict[tuple[str, str], SocketRuntimeState],
    stations: Mapping[str, GreenFluxStation],
) -> None:
    """Apply a merged OCPI session scoped to one authorized station/EVSE."""
    station = stations.get(str(record.get("charge_station_id", "")))
    timestamp = _parse_datetime(record.get("last_updated"))
    if station is None or timestamp is None:
        return
    targets = _matching_socket_keys(
        station.sockets, _text(record.get("evse_uid")), _text(record.get("connector_id"))
    )
    if len(targets) != 1 or not record.get("evse_uid"):
        return
    state = states.setdefault((station.charger_id, targets[0]), SocketRuntimeState())
    if state.ocpi_session_at is not None and timestamp <= state.ocpi_session_at:
        return
    session_id = _text(record.get("id"))
    status = _norm(_text(record.get("status")) or "")
    if state.started_at is not None and timestamp < state.started_at:
        return
    if state.notification_session_id and session_id != state.notification_session_id:
        return
    if status in {"completed", "invalid"}:
        if state.ocpi_session_id and session_id != state.ocpi_session_id:
            return
        state.ocpi_session_id = None
    elif status in {"active", "pending"} and session_id and session_id != state.stopped_session_id:
        if state.stopped_at is not None and timestamp <= state.stopped_at:
            return
        state.ocpi_session_id = session_id
    else:
        return
    state.ocpi_session_at = timestamp
    state.session_energy_kwh = _number(record.get("kwh"))
    soc = _number(record.get("state_of_charge"))
    if soc is not None and 0 <= soc <= 100:
        state.ocpi_soc = soc


def apply_location_status(
    record: Mapping[str, Any],
    states: dict[tuple[str, str], SocketRuntimeState],
    stations: Mapping[str, GreenFluxStation],
) -> None:
    """Track OCPI EVSE status as a fallback for recent OCPP status."""
    station = stations.get(str(record.get("charge_station_id", "")))
    timestamp = _parse_datetime(record.get("last_updated"))
    evse_uid = _text(record.get("evse_uid"))
    raw_status = _text(record.get("status"))
    if station is None or timestamp is None or not evse_uid or not raw_status:
        return
    for key in _matching_socket_keys(station.sockets, evse_uid, _text(record.get("connector_id"))):
        state = states.setdefault((station.charger_id, key), SocketRuntimeState())
        if state.ocpi_status_at is None or timestamp > state.ocpi_status_at:
            state.ocpi_status = raw_status
            state.ocpi_status_at = timestamp


def apply_meter_values(
    records: Iterable[Mapping[str, Any]],
    states: dict[tuple[str, str], SocketRuntimeState],
    station_sockets: Mapping[str, tuple[GreenFluxSocket, ...]],
) -> None:
    """Apply EVSE readings without attributing station totals to sockets."""
    for record in records:
        charger_id = _text(_pick(record, "charge_station_id", "chargeStationId"))
        if not charger_id or charger_id not in station_sockets:
            continue
        meter_type = _norm(_text(_pick(record, "meter_type")) or "")
        if meter_type in {"s0", "0"}:
            continue
        evse_id = _text(_pick(record, "evse_id", "evseUid"))
        connector_id = _text(_pick(record, "connector_id", "connectorId"))
        if connector_id == "0" or (not evse_id and not connector_id):
            continue
        targets = _matching_socket_keys(station_sockets[charger_id], evse_id, connector_id)
        if len(targets) != 1:
            _LOGGER.debug("Ignoring GreenFlux meter value with unresolved EVSE/connector")
            continue
        timestamp = _parse_datetime(_pick(record, "timestamp")) or _parse_datetime(_pick(record, "created"))
        if timestamp is None:
            continue
        state = states.setdefault((charger_id, targets[0]), SocketRuntimeState())
        session_id = _text(_pick(record, "session_id", "sessionId"))
        if session_id and (state.meter.session_at is None or timestamp > state.meter.session_at):
            state.meter.session_id = session_id
            state.meter.session_at = timestamp

        measurand = _norm(_text(_pick(record, "measurand")) or "")
        value = _number(_pick(record, "value"))
        unit = (_text(_pick(record, "unit")) or "").casefold()
        factor = _METER_UNITS.get(measurand, {}).get(unit)
        if value is None or factor is None or not math.isfinite(value * factor):
            continue
        phase = (_text(_pick(record, "phase")) or "").casefold()
        if phase in {"none", "total"}:
            phase = ""
        previous = state.meter.samples.get(measurand)
        if previous is None or timestamp > previous[0]:
            state.meter.samples[measurand] = (timestamp, {phase: value * factor})
        elif timestamp == previous[0]:
            previous[1].setdefault(phase, value * factor)


_METER_UNITS = {
    "poweractiveimport": {"": 1, "w": 1, "kw": 1000, "mw": 1_000_000},
    "energyactiveimportregister": {"": 0.001, "wh": 0.001, "kwh": 1, "mwh": 1000},
    "poweroffered": {"w": 1, "kw": 1000, "mw": 1_000_000},
    "currentimport": {"a": 1, "ma": 0.001},
    "currentoffered": {"a": 1, "ma": 0.001},
    "voltage": {"v": 1, "kv": 1000},
    "soc": {"percent": 1, "%": 1},
    "temperature": {"celsius": 1, "c": 1},
    "frequency": {"hz": 1},
    "powerfactor": {"": 1},
}


def _next_status_schedule(
    raw: Mapping[str, Any],
) -> tuple[str | None, datetime | None, datetime | None, str | None]:
    """Return the current/next schedule item, or the most recent past item."""
    now = datetime.now(timezone.utc)
    candidates: list[tuple[datetime, datetime | None, str | None, str | None]] = []
    for item in _mapping_list(_pick(raw, "status_schedule", "statusSchedule")):
        start = _parse_datetime(_pick(item, "period_begin", "periodBegin"))
        if start is None:
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        else:
            start = start.astimezone(timezone.utc)
        end = _parse_datetime(_pick(item, "period_end", "periodEnd"))
        if end is not None:
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            else:
                end = end.astimezone(timezone.utc)
        candidates.append(
            (
                start,
                end,
                normalize_status(_pick(item, "status", "state")),
                _text(_pick(item, "status_message", "statusMessage", "message")),
            )
        )
    if not candidates:
        return None, None, None, None

    current_or_future = [
        item for item in candidates if item[1] is None or item[1] >= now
    ]
    if current_or_future:
        start, end, status, message = min(
            current_or_future, key=lambda item: item[0]
        )
    else:
        start, end, status, message = max(candidates, key=lambda item: item[0])

    return status, start, end, message


def _state_of_charge(payload: Mapping[str, Any]) -> float | None:
    """Extract vehicle state of charge when an OCPP payload reports it."""
    direct = _number(
        _first_non_none(
            _pick(payload, "state_of_charge", "stateOfCharge", "soc", "SoC"),
            _find_recursive(payload, "state_of_charge", "stateOfCharge"),
        )
    )
    if direct is not None:
        return direct

    def walk(value: Any) -> float | None:
        if isinstance(value, Mapping):
            measurand = (_text(_pick(value, "measurand")) or "").casefold()
            if measurand in {"soc", "stateofcharge", "state_of_charge"}:
                result = _number(_pick(value, "value"))
                if result is not None:
                    return result
            for child in value.values():
                found = walk(child)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child)
                if found is not None:
                    return found
        return None

    return walk(payload)

def normalize_status(value: Any) -> str:
    """Map GreenFlux/OCPP statuses to the requested Home Assistant state set."""
    if value is None:
        return DEFAULT_STATUS
    raw = re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()
    direct = {
        "AVAILABLE": "AVAILABLE",
        "BLOCKED": "BLOCKED",
        "CHARGING": "CHARGING",
        "INOPERATIVE": "INOPERATIVE",
        "OUTOFORDER": "OUTOFORDER",
        "PLANNED": "PLANNED",
        "REMOVED": "REMOVED",
        "RESERVED": "RESERVED",
        "UNKNOWN": "UNKNOWN",
    }
    if raw in direct:
        return direct[raw]
    if raw in {
        "PREPARING",
        "SUSPENDEDEV",
        "SUSPENDEDEVSE",
        "FINISHING",
        "OCCUPIED",
    }:
        return "CHARGING"
    if raw == "FAULTED":
        return "OUTOFORDER"
    if raw == "UNAVAILABLE":
        return "INOPERATIVE"
    return DEFAULT_STATUS if DEFAULT_STATUS in STATUS_OPTIONS else "UNKNOWN"


def _matching_socket_keys(
    sockets: tuple[GreenFluxSocket, ...],
    evse_uid: str | None,
    connector_id: str | None,
) -> list[str]:
    """Resolve a notification to one or more sockets without broad false matches."""
    matches = list(sockets)
    if evse_uid:
        matches = [
            item
            for item in matches
            if evse_uid in {item.evse_uid, item.evse_id}
        ]
        if not matches:
            return []
        if len(matches) == 1:
            return [matches[0].key]
    if connector_id and connector_id != "0":
        matches = [item for item in matches if item.connector_id == connector_id]
        if not matches:
            return []
    return [item.key for item in matches]


def _transaction_id(payload: Mapping[str, Any]) -> str | None:
    """Extract an OCPP 1.6 or OCPP 2.0.1 transaction ID."""
    direct = _text(_pick(payload, "transaction_id", "transactionId"))
    if direct:
        return direct
    transaction_obj = _pick(payload, "transaction_info", "transactionInfo")
    if isinstance(transaction_obj, Mapping):
        return _text(_pick(transaction_obj, "transaction_id", "transactionId"))
    return None


def _payload(record: Mapping[str, Any]) -> Mapping[str, Any]:
    value = _pick(
        record,
        "charge_station_message_payload",
        "chargeStationMessagePayload",
        "payload",
    )
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _notification_time(record: Mapping[str, Any]) -> datetime:
    return (
        _parse_datetime(_pick(_payload(record), "timestamp"))
        or _parse_datetime(_pick(record, "timestamp", "created"))
        or datetime.min.replace(tzinfo=timezone.utc)
    )


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.year < 2000:
            return None
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _meter_setting(raw: Mapping[str, Any], key: str) -> Any:
    direct = _find_recursive(raw, key)
    if direct is not None:
        return direct
    configuration = _find_recursive(raw, "configurationKey", "configuration")
    for item in _mapping_list(configuration):
        if _norm(_text(_pick(item, "key", "name")) or "") == _norm(key):
            return _pick(item, "value")
    return None


def _metadata_text(raw: Mapping[str, Any], *names: str) -> str | None:
    """Read metadata from the top level first, then tolerate nested API shapes."""
    return _text(_first_non_none(_pick(raw, *names), _find_recursive(raw, *names)))


def _find_recursive(value: Any, *names: str) -> Any:
    wanted = {_norm(name) for name in names}
    if isinstance(value, Mapping):
        for key, child in value.items():
            if _norm(str(key)) in wanted and child not in (None, ""):
                return child
            found = _find_recursive(child, *names)
            if found not in (None, ""):
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_recursive(child, *names)
            if found not in (None, ""):
                return found
    return None


def _pick(mapping: Mapping[str, Any], *names: str) -> Any:
    normalized = {_norm(str(key)): value for key, value in mapping.items()}
    for name in names:
        key = _norm(name)
        if key in normalized:
            return normalized[key]
    return None


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _mapping_list(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Mapping)]
    return []


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_non_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None

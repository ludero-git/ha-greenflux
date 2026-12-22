"""Regression tests for the GreenFlux status and meter merge."""

from datetime import datetime, timedelta, timezone
from unittest import TestCase

from custom_components.greenflux.models import (
    apply_location_status,
    apply_meter_values,
    apply_notifications,
    apply_session_update,
    normalize_station,
)


class TelemetryTest(TestCase):
    def setUp(self):
        self.station = normalize_station({
            "charge_station_id": "CP-1", "location_id": "LOC",
            "evses": [{"uid": "EVSE", "id": 1, "connectors": [{"id": 1}, {"id": 2}]}],
        })
        self.stations = {"CP-1": self.station}
        self.sockets = {"CP-1": self.station.sockets}
        self.states = {}
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)

    def notification(self, seconds, action, payload):
        time = self.now + timedelta(seconds=seconds)
        apply_notifications([{
            "charge_station_id": "CP-1", "evse_id": "EVSE",
            "message_action": action, "created": (time + timedelta(minutes=3)).isoformat(),
            "payload": {"connectorId": 1, "timestamp": time.isoformat(), **payload},
        }], self.states, self.sockets)

    def meter(self, seconds, value, **fields):
        apply_meter_values([{
            "charge_station_id": "CP-1", "evse_id": "EVSE", "connector_id": 1,
            "timestamp": (self.now + timedelta(seconds=seconds)).isoformat(),
            "meter_type": "EVSE", "measurand": "Power.Active.Import", "unit": "W",
            "value": value, **fields,
        }], self.states, self.sockets)

    @property
    def state(self):
        return self.states["CP-1", self.station.sockets[0].key]

    def test_ocpp_status_uses_event_time_and_preserves_legacy_state(self):
        self.notification(20, "StatusNotification", {"status": "SuspendedEV"})
        self.notification(10, "StatusNotification", {"status": "Charging"})
        self.assertEqual(self.state.status, "CHARGING")
        self.assertEqual(self.state.charging_state, "suspended_ev")

    def test_ocpp_201_refines_occupied(self):
        self.notification(0, "StatusNotification", {"connectorStatus": "Occupied"})
        self.notification(10, "TransactionEvent", {
            "eventType": "Updated", "transactionInfo": {"transactionId": "tx", "chargingState": "EVConnected"},
        })
        self.assertEqual(self.state.charging_state, "preparing")
        self.notification(20, "TransactionEvent", {
            "eventType": "Updated", "transactionInfo": {"transactionId": "tx", "chargingState": "Charging"},
        })
        self.assertEqual(self.state.charging_state, "charging")

    def test_unrelated_stop_and_delayed_meters_cannot_replace_newer_power(self):
        self.notification(5, "StartTransaction", {"transactionId": "2"})
        self.meter(20, 2000, session_id="new")
        self.notification(10, "StopTransaction", {"transactionId": "1"})
        self.meter(16, 300, session_id="old")
        self.assertEqual(self.state.power(self.now + timedelta(seconds=21), timedelta(minutes=3)), 2000)
        self.assertEqual(self.state.session_id, "new")

    def test_stop_only_infers_zero_until_a_new_session_or_newer_reading(self):
        self.notification(0, "StartTransaction", {"transactionId": "1"})
        self.meter(10, 300, session_id="one")
        self.notification(15, "StopTransaction", {"transactionId": "1"})
        self.meter(12, 250, session_id="one")
        max_age = timedelta(minutes=3)
        self.assertEqual(self.state.power(self.now + timedelta(seconds=16), max_age), 0)
        self.assertIsNone(self.state.session_id)
        self.meter(18, 30, session_id="one")
        self.assertIsNone(self.state.session_id)
        self.notification(21, "StartTransaction", {"transactionId": "2"})
        self.assertIsNone(self.state.power(self.now + timedelta(seconds=22), max_age))
        self.meter(30, 500, session_id="two")
        self.assertEqual(self.state.power(self.now + timedelta(seconds=31), max_age), 500)
        self.assertIsNone(self.state.power(self.now + timedelta(minutes=4), max_age))

    def test_station_and_ambiguous_evses_do_not_update_socket(self):
        self.meter(0, 9000, meter_type="S0")
        self.meter(0, 9000, connector_id=0)
        self.meter(0, 9000, connector_id=None)
        self.assertEqual(self.states, {})

    def test_same_sample_can_arrive_by_phase_and_energy_has_own_time(self):
        self.meter(10, 1000, phase="L1")
        self.meter(10, 2000, phase="L2")
        self.meter(10, 2000, phase="L2")
        self.meter(5, 8000, phase="L3")
        self.meter(20, 5500, unit="Wh", measurand="Energy.Active.Import.Register")
        self.assertEqual(self.state.power(self.now + timedelta(seconds=21), timedelta(minutes=3)), 3000)
        self.assertEqual(self.state.energy_kwh, 5.5)

    def test_available_clears_stale_power_and_soc_without_stop(self):
        self.notification(0, "StartTransaction", {"transactionId": "1"})
        self.meter(10, 7400)
        self.meter(10, 62, unit="%", measurand="SoC")
        self.assertEqual(self.state.power(self.now + timedelta(seconds=15), timedelta(minutes=10)), 7400)
        self.assertEqual(self.state.reported_soc, 62)
        self.notification(15, "StatusNotification", {"status": "SuspendedEV"})
        self.assertEqual(self.state.power(self.now + timedelta(seconds=18), timedelta(minutes=10)), 0.0)
        self.assertEqual(self.state.reported_soc, 62)
        self.notification(20, "StatusNotification", {"status": "Available"})
        self.assertEqual(self.state.power(self.now + timedelta(seconds=25), timedelta(minutes=10)), 0.0)
        self.assertIsNone(self.state.reported_soc)
        self.assertEqual(self.state.power_updated_at, self.now + timedelta(seconds=10))

    def test_ocpi_only_session_and_location_fallback(self):
        record = {"charge_station_id": "CP-1", "evse_uid": "EVSE", "connector_id": "1",
                  "last_updated": self.now.isoformat()}
        apply_location_status({**record, "status": "CHARGING"}, self.states, self.stations)
        apply_session_update({**record, "id": "session", "status": "ACTIVE"}, self.states, self.stations)
        self.assertEqual(self.state.charging_state, "charging")
        self.assertEqual(self.state.session_id, "session")
        self.notification(20, "StatusNotification", {"status": "Finishing"})
        self.assertEqual(self.state.charging_state, "finishing")

    def test_station_meter_settings_are_optional(self):
        self.assertIsNone(self.station.meter_sample_interval)
        station = normalize_station({
            "charge_station_id": "CP-1",
            "configurationKey": [
                {"key": "MeterValueSampleInterval", "value": "60"},
                {"key": "MeterValuesSampledData", "value": "Power.Active.Import"},
            ],
        })
        self.assertEqual(station.meter_sample_interval, 60)
        self.assertEqual(station.meter_sampled_data, "Power.Active.Import")

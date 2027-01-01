from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from peripheral_battery_manager.drivers.known_hid import (
    GAMESIR_REQUEST, AjazzAk820ProDriver, GameSirNova2Lite2GDriver,
    VxeR1NKDriver, create_known_hid_registry, gamesir_valid, sonix_request,
    sonix_valid, transact_path, vxe_request, vxe_valid,
)
from peripheral_battery_manager.drivers.windows_hid_source import WindowsHIDSource
from peripheral_battery_manager.drivers.windows_bluetooth import build_bluetooth_results
from peripheral_battery_manager.identity import bluetooth_identity
from peripheral_battery_manager.models import (
    BatteryObservation, BatteryQuality, ChargingState,
    ConnectionState, ConnectionType, DeviceEndpoint, DeviceKind,
)
from peripheral_battery_manager.ui.dashboard import history_statistics


class BatteryEstimationUnknownChargingStateTests(unittest.TestCase):
    @staticmethod
    def _samples(levels, *, state="unknown", interval_minutes=10):
        start = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
        return tuple(
            SimpleNamespace(
                observed_at=start + timedelta(minutes=interval_minutes * index),
                level=int(level), charging_state=state, endpoint_id="endpoint-bt",
            )
            for index, level in enumerate(levels)
        )

    def test_unknown_charging_state_can_use_reliable_sustained_decline(self):
        stats = history_statistics(self._samples([90, 89, 88, 87, 86, 85]))
        self.assertIsNotNone(stats["drain_per_hour"])
        self.assertGreater(stats["drain_per_hour"], 0)
        self.assertIsNone(stats["hours_remaining"])  # six points are not enough for an ETA
        self.assertEqual(stats["discharge_samples"], 6)

    def test_unknown_state_recent_monotonic_rise_suppresses_eta(self):
        # Older discharge followed by a recent three-step rise is consistent
        # with the device having entered charging while Windows hides the state.
        stats = history_statistics(self._samples([85, 84, 83, 82, 83, 84, 85]))
        self.assertEqual(stats["rate_direction"], "charge")
        self.assertTrue(stats["charging_inferred"])
        self.assertIsNone(stats["charge_per_hour"])  # too few observations in the inferred run
        self.assertIsNone(stats["hours_to_full"])
        self.assertIsNone(stats["drain_per_hour"])
        self.assertIsNone(stats["hours_remaining"])

    def test_explicit_charging_or_full_latest_reading_suppresses_eta(self):
        samples = list(self._samples([90, 89, 88, 87, 86, 85]))
        samples[-1] = SimpleNamespace(
            observed_at=samples[-1].observed_at,
            level=samples[-1].level,
            charging_state="charging",
            endpoint_id=samples[-1].endpoint_id,
        )
        stats = history_statistics(samples)
        self.assertIsNone(stats["drain_per_hour"])
        self.assertIsNone(stats["hours_remaining"])

    def test_unknown_samples_can_join_a_known_discharge_session(self):
        samples = list(self._samples([90, 89, 88, 87, 86, 85]))
        samples[0] = SimpleNamespace(
            observed_at=samples[0].observed_at,
            level=samples[0].level,
            charging_state="discharging",
            endpoint_id=samples[0].endpoint_id,
        )
        stats = history_statistics(samples)
        self.assertIsNotNone(stats["drain_per_hour"])


class BluetoothAudioClassificationTests(unittest.TestCase):
    def test_common_earbud_names_are_classified_as_earbuds(self):
        for name in (
            "Sony WF-1000XM5", "Samsung Galaxy Buds2 Pro", "HONOR Earbuds X5",
            "OnePlus Buds Pro 2", "OPPO Enco Air3", "EarFun Air Pro 3",
        ):
            with self.subTest(name=name):
                identity = bluetooth_identity(name)
                self.assertIsNotNone(identity)
                self.assertEqual(identity.kind, DeviceKind.EARBUDS)

    def test_windows_hands_free_audio_profile_avoids_other_category(self):
        identity = bluetooth_identity("Bluetooth Audio 72", audio_profile=True)
        self.assertIsNotNone(identity)
        self.assertEqual(identity.kind, DeviceKind.HEADSET)

    def test_hands_free_metadata_is_applied_by_bluetooth_discovery(self):
        results = build_bluetooth_results({
            "audio-device": [{
                "name": "Bluetooth Audio 72", "connected": True, "battery": 60,
                "is_hfp": True, "class": "System",
            }],
        })
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].device.kind, DeviceKind.HEADSET)

    def test_generic_phone_friendly_name_is_classified_as_phone(self):
        identity = bluetooth_identity("My Phone")
        self.assertIsNotNone(identity)
        self.assertEqual(identity.kind, DeviceKind.PHONE)

    def test_non_audio_unknown_stays_other(self):
        identity = bluetooth_identity("Unidentified Bluetooth Peripheral")
        self.assertIsNotNone(identity)
        self.assertEqual(identity.kind, DeviceKind.OTHER)




class ExistingDeviceClassificationTests(unittest.TestCase):
    def test_saved_device_kind_survives_rediscovery_without_a_name_category_cue(self):
        import tempfile
        from pathlib import Path

        from peripheral_battery_manager.device_manager import DeviceManager
        from peripheral_battery_manager.identity import stable_device_id, stable_endpoint_id
        from peripheral_battery_manager.models import Device, DeviceEndpoint
        from peripheral_battery_manager.services.contracts import PollBatch, PollResult
        from peripheral_battery_manager.services.polling import PollingService
        from peripheral_battery_manager.storage.database import BatteryDatabase

        identity_key = "windows-bluetooth-name:personal device"
        device_id = stable_device_id(identity_key)
        endpoint_id = stable_endpoint_id(identity_key)
        saved_device = Device(id=device_id, name="Personal Device", kind=DeviceKind.PHONE)
        endpoint = DeviceEndpoint(
            id=endpoint_id, device_id=device_id,
            connection_type=ConnectionType.BLUETOOTH,
            hardware_id="winbt-sha256:test-identity",
            product_name="Personal Device",
            connection_state=ConnectionState.CONNECTED,
        )

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            database.save_device(saved_device)
            database.save_endpoint(endpoint)
            manager = DeviceManager()
            service = PollingService(manager, database, ())
            try:
                # The current name-only classifier has no evidence to call this a
                # phone. Existing saved classification must not be downgraded.
                rediscovered = Device(
                    id=device_id, name="Personal Device", kind=DeviceKind.OTHER,
                )
                result = PollResult(
                    rediscovered, endpoint, None, ConnectionState.CONNECTED,
                    "Windows reports the Bluetooth endpoint as connected",
                )
                service._apply_batch(PollBatch("test-bluetooth", (result,), True))

                self.assertEqual(manager.get_device(device_id).kind, DeviceKind.PHONE)
                self.assertEqual(database.get_device(device_id).kind, DeviceKind.PHONE)
            finally:
                service.close()

    def test_avrcp_merge_does_not_downgrade_a_saved_device_category(self):
        import tempfile
        from pathlib import Path

        from peripheral_battery_manager.identity import stable_device_id
        from peripheral_battery_manager.models import Device
        from peripheral_battery_manager.storage.database import BatteryDatabase

        identity_key = "windows-bluetooth-name:personal device"
        target_id = stable_device_id(identity_key)
        saved_device = Device(
            id=target_id, name="Personal Device", kind=DeviceKind.PHONE,
        )
        avrcp_ghost = Device(
            id="legacy-avrcp-service-record",
            name="Personal Device AVRCP Transport",
            kind=DeviceKind.OTHER,
        )

        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            try:
                database.save_devices((saved_device, avrcp_ghost))
                aliases = database.merge_known_device_aliases()
                self.assertEqual(aliases.get(avrcp_ghost.id), target_id)
                self.assertEqual(database.get_device(target_id).kind, DeviceKind.PHONE)
                self.assertIsNone(database.get_device(avrcp_ghost.id))
            finally:
                database.close()


class USBHIDDiscoveryTests(unittest.TestCase):
    class FakeHID:
        def __init__(self, entries):
            self.entries = entries

        def enumerate(self):
            return list(self.entries)

    @staticmethod
    def _entry(**overrides):
        item = {
            "path": b"\\\\?\\HID#VID_1234&PID_5678&MI_00#7&TEST&0&0000",
            "vendor_id": 0x1234,
            "product_id": 0x5678,
            "interface_number": 0,
            "usage_page": 0x01,
            "usage": 0x02,
            "bus_type": 0x01,
            "product_string": "Contoso USB Mouse",
            "manufacturer_string": "Contoso",
            "serial_number": "MOUSE-001",
        }
        item.update(overrides)
        return item

    def test_usb_hid_mouse_is_discovered_without_querying_battery_reports(self):
        fake = self.FakeHID([self._entry()])
        source = WindowsHIDSource(create_known_hid_registry(), hid_module=fake)
        batch = source.scan()
        self.assertTrue(batch.complete)
        self.assertEqual(len(batch.results), 1)
        result = batch.results[0]
        self.assertEqual(result.device.kind, DeviceKind.MOUSE)
        self.assertEqual(result.endpoint.connection_type, ConnectionType.USB)
        self.assertEqual(result.connection_state, ConnectionState.CONNECTED)
        self.assertIsNone(result.observation)
        self.assertIn("no battery/feature reports were read", result.state_evidence)

    def test_wireless_receiver_names_are_not_misreported_as_wired_peripherals(self):
        fake = self.FakeHID([self._entry(product_string="Contoso Wireless Receiver")])
        source = WindowsHIDSource(create_known_hid_registry(), hid_module=fake)
        batch = source.scan()
        self.assertTrue(batch.complete)
        self.assertEqual(batch.results, ())

    def test_known_wireless_receiver_vid_pid_is_not_duplicated_as_usb_wired(self):
        fake = self.FakeHID([self._entry(
            vendor_id=0x373B, product_id=0x1216, product_string="VXE R1 NK",
            serial_number="VXE-RECEIVER",
        )])
        source = WindowsHIDSource(create_known_hid_registry(), hid_module=fake)
        batch = source.scan()
        self.assertTrue(batch.complete)
        self.assertEqual(batch.results, ())

    def test_non_usb_hid_bus_is_not_classified_as_wired(self):
        fake = self.FakeHID([self._entry(bus_type=0x02)])
        source = WindowsHIDSource(create_known_hid_registry(), hid_module=fake)
        batch = source.scan()
        self.assertTrue(batch.complete)
        self.assertEqual(batch.results, ())



class HIDQuerySchedulingTests(unittest.TestCase):
    class FakeHID:
        def enumerate(self):
            return [{
                "path": b"\\\\?\\HID#VID_373B&PID_1216&MI_02#7&VXE&0&0000",
                "vendor_id": 0x373B,
                "product_id": 0x1216,
                "interface_number": 2,
                "usage_page": 0xFF05,
                "usage": 0x0001,
                "bus_type": 0x01,
                "product_string": "VXE R1 NK",
                "manufacturer_string": "VXE",
                "serial_number": "VXE-RECEIVER-TEST",
            }]

    def _source_and_driver(self):
        registry = create_known_hid_registry()
        driver = next(item for item in registry.all() if isinstance(item, VxeR1NKDriver))
        return WindowsHIDSource(registry, hid_module=self.FakeHID()), driver

    @staticmethod
    def _observation(endpoint):
        return BatteryObservation(
            endpoint.device_id, endpoint.id, 88, ChargingState.DISCHARGING,
            "vxe-r1-nk-2_4g", BatteryQuality.VERIFIED,
        )

    def test_successful_query_is_not_repeated_before_driver_minimum(self):
        source, driver = self._source_and_driver()
        clock = [100.0]
        with patch(
            "peripheral_battery_manager.drivers.windows_hid_source.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            with patch.object(
                driver, "read_battery",
                side_effect=lambda endpoint, _context: self._observation(endpoint),
            ) as reader:
                first = source.scan()
                endpoint_id = first.results[0].endpoint.id
                self.assertEqual(reader.call_count, 1)

                immediate = source.scan()
                self.assertEqual(immediate.results, ())
                self.assertEqual(immediate.preserved_endpoint_ids, (endpoint_id,))
                self.assertEqual(reader.call_count, 1)

                clock[0] += 59
                still_early = source.scan()
                self.assertEqual(still_early.preserved_endpoint_ids, (endpoint_id,))
                self.assertEqual(reader.call_count, 1)

                clock[0] += 1
                due = source.scan()
                self.assertEqual(len(due.results), 1)
                self.assertEqual(due.preserved_endpoint_ids, ())
                self.assertEqual(reader.call_count, 2)

    def test_failed_reads_back_off_exponentially_and_success_resets_failures(self):
        source, driver = self._source_and_driver()
        clock = [1000.0]
        calls = []

        def read(endpoint, _context):
            calls.append(endpoint.id)
            return None if len(calls) < 3 else self._observation(endpoint)

        with patch(
            "peripheral_battery_manager.drivers.windows_hid_source.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            with patch.object(driver, "read_battery", side_effect=read):
                source.scan()
                endpoint_id = next(iter(source._query_schedule))
                next_query, failures, _seen = source._query_schedule[endpoint_id]
                self.assertEqual(failures, 1)
                self.assertEqual(next_query - clock[0], 120.0)

                clock[0] = next_query - 1
                skipped = source.scan()
                self.assertEqual(skipped.preserved_endpoint_ids, (endpoint_id,))
                self.assertEqual(len(calls), 1)

                clock[0] += 1
                source.scan()
                next_query, failures, _seen = source._query_schedule[endpoint_id]
                self.assertEqual(failures, 2)
                self.assertEqual(next_query - clock[0], 240.0)

                clock[0] = next_query
                source.scan()
                next_query, failures, _seen = source._query_schedule[endpoint_id]
                self.assertEqual(failures, 0)
                self.assertEqual(next_query - clock[0], 60.0)
                self.assertEqual(len(calls), 3)

    def test_repeated_failures_are_capped_at_thirty_minutes(self):
        source, driver = self._source_and_driver()
        clock = [50.0]
        with patch(
            "peripheral_battery_manager.drivers.windows_hid_source.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            with patch.object(driver, "read_battery", return_value=None) as reader:
                last_delay = 0.0
                for _ in range(7):
                    source.scan()
                    endpoint_id = next(iter(source._query_schedule))
                    next_query, failures, _seen = source._query_schedule[endpoint_id]
                    last_delay = next_query - clock[0]
                    self.assertLessEqual(last_delay, 30 * 60)
                    clock[0] = next_query

                self.assertEqual(reader.call_count, 7)
                self.assertEqual(failures, 7)
                self.assertEqual(last_delay, 30 * 60)

    def test_reader_exception_also_triggers_backoff(self):
        source, driver = self._source_and_driver()
        clock = [10.0]
        with patch(
            "peripheral_battery_manager.drivers.windows_hid_source.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            with patch.object(driver, "read_battery", side_effect=OSError("read failed")):
                batch = source.scan()
                self.assertEqual(len(batch.results), 1)
                endpoint_id = batch.results[0].endpoint.id
                next_query, failures, _seen = source._query_schedule[endpoint_id]
                self.assertEqual(failures, 1)
                self.assertEqual(next_query - clock[0], 120.0)
                self.assertEqual(batch.results[0].connection_state, ConnectionState.UNKNOWN)

    def test_skipped_endpoint_remains_known_during_complete_hid_enumeration(self):
        import tempfile
        from pathlib import Path

        from peripheral_battery_manager.device_manager import DeviceManager
        from peripheral_battery_manager.services.polling import PollingService
        from peripheral_battery_manager.storage.database import BatteryDatabase

        source, driver = self._source_and_driver()
        clock = [500.0]
        with tempfile.TemporaryDirectory() as directory:
            database = BatteryDatabase(Path(directory) / "history.db")
            manager = DeviceManager()
            service = PollingService(manager, database, (source,))
            try:
                with patch(
                    "peripheral_battery_manager.drivers.windows_hid_source.time.monotonic",
                    side_effect=lambda: clock[0],
                ):
                    with patch.object(
                        driver, "read_battery",
                        side_effect=lambda endpoint, _context: self._observation(endpoint),
                    ):
                        first = source.scan()
                        service._apply_batch(first)
                        endpoint_id = first.results[0].endpoint.id
                        self.assertEqual(
                            manager.get_endpoint(endpoint_id).connection_state,
                            ConnectionState.CONNECTED,
                        )

                        skipped = source.scan()
                        self.assertEqual(skipped.preserved_endpoint_ids, (endpoint_id,))
                        service._apply_batch(skipped)
                        self.assertEqual(
                            manager.get_endpoint(endpoint_id).connection_state,
                            ConnectionState.CONNECTED,
                        )
            finally:
                service.close()





class KnownHIDProtocolContractTests(unittest.TestCase):
    def test_vxe_request_and_response_validation(self):
        expected = bytearray(64)
        expected[0], expected[2], expected[5], expected[6], expected[7] = (
            0x08, 0x72, 0x01, 0x07, 0x01
        )
        self.assertEqual(vxe_request(), bytes(expected))

        reply = bytearray(10)
        reply[0], reply[1], reply[5], reply[7] = 0x08, 0x72, 0x07, 100
        self.assertTrue(vxe_valid(bytes(reply)))
        reply[7] = 101
        self.assertFalse(vxe_valid(bytes(reply)))
        reply[7] = 100
        reply[5] = 0x06
        self.assertFalse(vxe_valid(bytes(reply)))
        self.assertFalse(vxe_valid(bytes(reply[:9])))

    def test_sonix_request_shape_checksum_and_response_header(self):
        request = sonix_request()
        self.assertEqual(len(request), 33)
        self.assertEqual(request[:3], bytes((0x00, 0x20, 0x01)))
        self.assertEqual(request[32], sum(request[1:32]) & 0xFF)
        self.assertTrue(sonix_valid(bytes((0x20, 0x01, 0x00, 0x00))))
        self.assertFalse(sonix_valid(bytes((0x20, 0x00, 0x00, 0x00))))
        self.assertFalse(sonix_valid(bytes((0x20, 0x01, 0x00))))

    def test_gamesir_request_and_report_validation_boundaries(self):
        self.assertEqual(GAMESIR_REQUEST, bytes((0x00, 0x01, 0x01)))
        reply = bytearray(19)
        reply[0], reply[18] = 0x01, 100
        self.assertTrue(gamesir_valid(bytes(reply)))
        reply[18] = 0xFF
        self.assertTrue(gamesir_valid(bytes(reply)))
        reply[18] = 101
        self.assertFalse(gamesir_valid(bytes(reply)))
        reply[18] = 50
        reply[0] = 0x02
        self.assertFalse(gamesir_valid(bytes(reply)))
        self.assertFalse(gamesir_valid(bytes(reply[:18])))

    def test_vxe_driver_decodes_only_validated_percent_and_charge_state(self):
        from peripheral_battery_manager.drivers.base import DriverContext

        driver = VxeR1NKDriver()
        endpoint = DeviceEndpoint(
            id="vxe-endpoint", device_id="vxe-device",
            connection_type=ConnectionType.WIRELESS_2_4_GHZ,
            hardware_id="hid-sha256:test-vxe", vendor_id=0x373B,
            product_id=0x1216, interface_number=2, usage_page=0xFF05, usage=0x0001,
        )
        reply = bytearray(10)
        reply[0], reply[1], reply[3], reply[5], reply[7] = 0x08, 0x72, 0x3B, 0x07, 88
        with patch(
            "peripheral_battery_manager.drivers.known_hid.transact_path",
            return_value=bytes(reply),
        ) as transact:
            observation = driver.read_battery(
                endpoint, DriverContext(native_handles=(b"native-vxe-path",))
            )
        self.assertEqual(observation.level, 88)
        self.assertEqual(observation.charging_state, ChargingState.CHARGING)
        self.assertEqual(observation.quality, BatteryQuality.VERIFIED)
        self.assertEqual(transact.call_args.args[0], b"native-vxe-path")
        self.assertEqual(transact.call_args.args[1], vxe_request())

    def test_ajazz_response_never_becomes_an_unverified_percentage(self):
        from peripheral_battery_manager.drivers.base import DriverContext

        driver = AjazzAk820ProDriver()
        endpoint = DeviceEndpoint(
            id="ajazz-endpoint", device_id="ajazz-device",
            connection_type=ConnectionType.WIRELESS_2_4_GHZ,
            hardware_id="hid-sha256:test-ajazz", vendor_id=0x0C45,
            product_id=0xFDFD, interface_number=3, usage_page=0xFF60, usage=0x0061,
        )
        reply = bytes((0x20, 0x01, 0x00, 0x00))
        with patch(
            "peripheral_battery_manager.drivers.known_hid.transact_path",
            return_value=reply,
        ):
            observation = driver.read_battery(
                endpoint, DriverContext(native_handles=(b"native-ajazz-path",))
            )
        self.assertIsNone(observation.level)
        self.assertEqual(observation.raw_value, 0)
        self.assertEqual(observation.quality, BatteryQuality.UNKNOWN)

    def test_gamesir_ff_marker_is_charging_without_a_fabricated_level(self):
        from peripheral_battery_manager.drivers.base import DriverContext

        driver = GameSirNova2Lite2GDriver()
        endpoint = DeviceEndpoint(
            id="gamesir-endpoint", device_id="gamesir-device",
            connection_type=ConnectionType.WIRELESS_2_4_GHZ,
            hardware_id="hid-sha256:test-gamesir", vendor_id=0x3537,
            product_id=0x1098, usage_page=0xFF7A,
        )
        reply = bytearray(19)
        reply[0], reply[18] = 0x01, 0xFF
        with patch(
            "peripheral_battery_manager.drivers.known_hid.transact_path",
            return_value=bytes(reply),
        ) as transact:
            observation = driver.read_battery(
                endpoint, DriverContext(native_handles=(b"native-gamesir-path",))
            )
        self.assertIsNone(observation.level)
        self.assertEqual(observation.charging_state, ChargingState.CHARGING)
        self.assertEqual(observation.raw_value, 0xFF)
        self.assertEqual(transact.call_args.args[1], GAMESIR_REQUEST)

        reply[18] = 45
        with patch(
            "peripheral_battery_manager.drivers.known_hid.transact_path",
            return_value=bytes(reply),
        ):
            discharging = driver.read_battery(
                endpoint, DriverContext(native_handles=(b"native-gamesir-path",))
            )
        self.assertEqual(discharging.level, 45)
        self.assertEqual(discharging.charging_state, ChargingState.DISCHARGING)

    def test_transact_path_preserves_native_path_and_closes_handle(self):
        reply = bytes((0x08, 0x72, 0x00, 0x3B, 0x00, 0x07, 0x00, 88, 0x00, 0x00))

        class FakeHandle:
            def __init__(self):
                self.path = None
                self.nonblocking = []
                self.read_calls = 0
                self.writes = []
                self.closed = False

            def open_path(self, path):
                self.path = path

            def set_nonblocking(self, value):
                self.nonblocking.append(value)

            def read(self, _size, *_args):
                self.read_calls += 1
                return [] if self.read_calls == 1 else list(reply)

            def write(self, data):
                self.writes.append(data)
                return len(data)

            def close(self):
                self.closed = True

        handle = FakeHandle()
        api = SimpleNamespace(device=lambda: handle)
        result = transact_path(
            b"native-hidapi-path", b"\x01\x02",
            lambda payload: payload == reply, timeout=0.1, hid_module=api,
        )
        self.assertEqual(result, reply)
        self.assertEqual(handle.path, b"native-hidapi-path")
        self.assertEqual(handle.nonblocking, [1, 0])
        self.assertEqual(handle.writes, [[0x01, 0x02]])
        self.assertTrue(handle.closed)

    def test_transact_path_closes_handle_when_open_fails(self):
        class FakeHandle:
            def __init__(self):
                self.closed = False

            def open_path(self, _path):
                raise OSError("device unavailable")

            def close(self):
                self.closed = True

        handle = FakeHandle()
        api = SimpleNamespace(device=lambda: handle)
        self.assertIsNone(
            transact_path(b"native-path", b"\x01", lambda _reply: True, hid_module=api)
        )
        self.assertTrue(handle.closed)


if __name__ == "__main__":
    unittest.main()

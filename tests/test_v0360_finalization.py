from __future__ import annotations

import unittest
from datetime import datetime, timezone

from peripheral_battery_manager.device_manager import DeviceManager
from peripheral_battery_manager.models import (
    ConnectionState, ConnectionType, DeviceEndpoint, connection_state_label,
)


def endpoint(endpoint_id, connection_type, state, evidence):
    return DeviceEndpoint(
        id=endpoint_id, device_id="gamesir", connection_type=connection_type,
        hardware_id=f"test-{endpoint_id}", connection_state=state, state_evidence=evidence,
    )


class FinalConnectionAggregationTests(unittest.TestCase):
    def test_disconnected_bluetooth_plus_absent_hid_receiver_is_offline(self):
        endpoints = (
            endpoint("bt", ConnectionType.BLUETOOTH, ConnectionState.DISCONNECTED,
                     "Windows reports all present matching Bluetooth endpoints as disconnected"),
            endpoint("hid", ConnectionType.WIRELESS_2_4_GHZ, ConnectionState.UNKNOWN,
                     "Previously known HID receiver/interface is absent from the current enumeration"),
        )
        state, evidence = DeviceManager._aggregate_state(endpoints)
        self.assertEqual(state, ConnectionState.DISCONNECTED)
        self.assertIn("currently present or connected", evidence)
        # Do not rewrite the endpoint-level evidence/status to hide uncertainty.
        self.assertEqual(endpoints[1].connection_state, ConnectionState.UNKNOWN)

    def test_missing_bluetooth_node_plus_disconnected_hid_is_offline(self):
        endpoints = (
            endpoint("bt", ConnectionType.BLUETOOTH, ConnectionState.UNKNOWN,
                     "Previously known Bluetooth device node is absent from the current present-device list"),
            endpoint("hid", ConnectionType.WIRELESS_2_4_GHZ, ConnectionState.DISCONNECTED,
                     "Device did not respond and receiver is present"),
        )
        state, _ = DeviceManager._aggregate_state(endpoints)
        self.assertEqual(state, ConnectionState.DISCONNECTED)

    def test_connected_path_wins_even_when_another_path_is_absent(self):
        endpoints = (
            endpoint("bt", ConnectionType.BLUETOOTH, ConnectionState.CONNECTED, "Valid response"),
            endpoint("hid", ConnectionType.WIRELESS_2_4_GHZ, ConnectionState.UNKNOWN,
                     "Previously known HID receiver/interface is absent from the current enumeration"),
        )
        state, _ = DeviceManager._aggregate_state(endpoints)
        self.assertEqual(state, ConnectionState.CONNECTED)

    def test_unexplained_unknown_still_keeps_aggregate_unknown(self):
        endpoints = (
            endpoint("bt", ConnectionType.BLUETOOTH, ConnectionState.DISCONNECTED, "Windows reports disconnected"),
            endpoint("hid", ConnectionType.WIRELESS_2_4_GHZ, ConnectionState.UNKNOWN,
                     "Receiver is present but returned no valid status"),
        )
        state, evidence = DeviceManager._aggregate_state(endpoints)
        self.assertEqual(state, ConnectionState.UNKNOWN)
        self.assertIn("no valid status", evidence)

    def test_all_explicitly_disconnected_paths_remain_disconnected(self):
        endpoints = (
            endpoint("bt", ConnectionType.BLUETOOTH, ConnectionState.DISCONNECTED, "BT disconnected"),
            endpoint("hid", ConnectionType.WIRELESS_2_4_GHZ, ConnectionState.DISCONNECTED, "HID disconnected"),
        )
        state, evidence = DeviceManager._aggregate_state(endpoints)
        self.assertEqual(state, ConnectionState.DISCONNECTED)
        self.assertIn("All known endpoints", evidence)

    def test_user_facing_disconnected_label_is_offline_without_changing_internal_value(self):
        self.assertEqual(connection_state_label(ConnectionState.DISCONNECTED), "Offline")
        self.assertEqual(ConnectionState.DISCONNECTED.value, "disconnected")
        self.assertEqual(connection_state_label(ConnectionState.UNKNOWN), "Unknown")


if __name__ == "__main__":
    unittest.main()

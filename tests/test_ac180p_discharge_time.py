"""AC180P runtime snapshots captured with the .NET client."""

import struct
import unittest

from bluetti_bt_lib.devices.ac180p import AC180P
from bluetti_bt_lib.fields import FieldName


class TestDischargeTime(unittest.TestCase):
    def setUp(self):
        self.station = AC180P()

    def test_combined_poll(self):
        requests = [
            (request.starting_address, request.quantity)
            for request in self.station.get_polling_registers()
            if 102 <= request.starting_address <= 105
        ]
        self.assertEqual(requests, [(102, 4)])

    def test_battery_and_runtime(self):
        data = self.station.parse(102, struct.pack(">4H", 80, 2, 565, 565))
        self.assertEqual(data[FieldName.BATTERY_SOC.value], 80)
        self.assertAlmostEqual(data[FieldName.TIME_REMAINING.value], 565 / 60)

    def test_use_time_to_empty_when_values_differ(self):
        data = self.station.parse(103, struct.pack(">3H", 2, 0, 637))
        self.assertAlmostEqual(data[FieldName.TIME_REMAINING.value], 637 / 60)

    def test_inactive_or_invalid_estimate(self):
        for snapshot in ((89, 1, 50, 50), (100, 0, 8659, 8659),
                         (40, 3, 14, 14), (40, 2, 0, 65535)):
            data = self.station.parse(102, struct.pack(">4H", *snapshot))
            self.assertIsNone(data[FieldName.TIME_REMAINING.value])

    def test_short_response_never_invents_estimate(self):
        data = self.station.parse(102, struct.pack(">3H", 80, 2, 565))
        self.assertNotIn(FieldName.TIME_REMAINING.value, data)

    def test_time_to_full_from_charging_snapshot(self):
        data = self.station.parse(102, struct.pack(">4H", 89, 1, 50, 50))
        self.assertEqual(data[FieldName.TIME_TO_FULL.value], 50)
        self.assertIsNone(data[FieldName.TIME_REMAINING.value])

    def test_charge_estimate_uses_register_104(self):
        data = self.station.parse(102, struct.pack(">4H", 62, 1, 126, 0))
        self.assertEqual(data[FieldName.TIME_TO_FULL.value], 126)

    def test_no_charge_estimate_at_idle_or_during_discharge(self):
        for snapshot in ((100, 0, 8659, 8659), (80, 2, 565, 565), (89, 1, 65535, 50)):
            data = self.station.parse(102, struct.pack(">4H", *snapshot))
            self.assertIsNone(data[FieldName.TIME_TO_FULL.value])

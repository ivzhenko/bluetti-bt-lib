"""Test AC180P mode changes using a simulated, already negotiated BLE session."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from bluetti_bt_lib import DeviceWriter, DeviceWriterConfig, FieldName
from bluetti_bt_lib.bluetooth.encryption import BluettiEncryption
from bluetti_bt_lib.devices.ac180p import AC180P
from bluetti_bt_lib.enums import ChargingMode
from bluetti_bt_lib.registers import ReadableRegisters, WriteableRegister, modbus_crc


MODE = FieldName.CTRL_CHARGING_MODE.value
READ = bytes(ReadableRegisters(2020, 1))


def mode_response(value):
    body = bytes((1, 3, 2, 0, value))
    return body + modbus_crc(body).to_bytes(2, "little")


class TestEncryptedChargingMode(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.crypto = BluettiEncryption()
        self.crypto.secure_aes_key = bytes(range(32))
        self.crypto.unsecure_aes_key = bytes(range(16))
        self.crypto.peer_pubkey = object()
        self.client = AsyncMock()
        self.client.address = "00:11:22:33:44:55"
        self.client.is_connected = True
        self.client.write_gatt_char.side_effect = self.reply
        self.writer = DeviceWriter(
            self.client, AC180P(), DeviceWriterConfig(use_encryption=True),
            lock=asyncio.Lock(),
        )
        self.sent = []
        self.responses = []
        factory = patch(
            "bluetti_bt_lib.bluetooth.device_reader.BluettiEncryption",
            return_value=self.crypto,
        )
        factory.start()
        self.addCleanup(factory.stop)

    async def reply(self, uuid, payload):
        key = self.crypto.secure_aes_key
        self.sent.append(bytes(self.crypto.aes_decrypt(payload, key, None)))
        response = self.responses.pop(0)
        encrypted = self.crypto.aes_encrypt(response, key, None)
        notify = self.client.start_notify.await_args.args[1]
        for part in (encrypted[:1], encrypted[1:20], encrypted[20:]):
            await notify(1, bytearray(part))

    async def test_write_and_verify(self):
        for option, value in (("STANDARD", 0), ("silent", 1), (ChargingMode.TURBO, 2)):
            with self.subTest(option=option):
                self.sent.clear()
                echo = bytes(WriteableRegister(2020, value))
                self.responses = [mode_response((value + 1) % 3), echo, mode_response(value)]
                await self.writer.write(MODE, option)
                self.assertEqual(self.sent, [READ, echo, READ])
                self.assertFalse(self.responses)

    async def test_no_write_if_already_set(self):
        self.responses = [mode_response(1)]
        await self.writer.write(MODE, 1)
        self.assertEqual(self.sent, [READ])

    async def test_reject_unsupported_commands_before_connecting(self):
        for option in ("CUSTOM", 3, True, -1, "300W"):
            with self.assertRaises(ValueError):
                await self.writer.write(MODE, option)
        with self.assertRaises(ValueError):
            await self.writer.write(FieldName.CTRL_AC.value, False)
        self.client.start_notify.assert_not_awaited()

    async def test_bad_crc_blocks_write(self):
        self.responses = [mode_response(0)[:-1] + b"\x00"]
        with self.assertRaisesRegex(ValueError, "read response"):
            await self.writer.write(MODE, "SILENT")
        self.assertEqual(self.sent, [READ])
        self.client.stop_notify.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_wrong_echo_fails_without_retry(self):
        self.responses = [mode_response(0), bytes(WriteableRegister(2020, 2))]
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            await self.writer.write(MODE, "SILENT")
        self.assertEqual(len(self.sent), 2)

    async def test_stale_readback_never_repeats_write(self):
        echo = bytes(WriteableRegister(2020, 1))
        self.responses = [mode_response(0), echo] + [mode_response(0)] * 3
        with self.assertRaisesRegex(ValueError, "Expected charging mode"):
            await self.writer.write(MODE, "SILENT")
        self.assertEqual(self.sent, [READ, echo, READ, READ, READ])

    async def test_timeout_propagates_and_releases_lock(self):
        self.client.write_gatt_char.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.writer.write(MODE, "SILENT")
        self.assertFalse(self.writer.polling_lock.locked())
        self.client.disconnect.assert_awaited_once()

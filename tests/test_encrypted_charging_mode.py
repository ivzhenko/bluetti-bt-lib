"""Test AC180P commands using a simulated, already negotiated BLE session."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from bluetti_bt_lib import DeviceWriter, DeviceWriterConfig, FieldName
from bluetti_bt_lib.bluetooth.encryption import BluettiEncryption
from bluetti_bt_lib.devices.ac180p import AC180P
from bluetti_bt_lib.enums import ChargingMode
from bluetti_bt_lib.registers import ReadableRegisters, WriteableRegister, modbus_crc


MODE = FieldName.CTRL_CHARGING_MODE.value
# Captured from an AC180P. Keep these independent of the request builder.
READ = bytes.fromhex("010307E40001C549")
STANDARD = bytes.fromhex("0103020000B844")
SILENT = bytes.fromhex("01030200017984")
SET_STANDARD = bytes.fromhex("010607E40000C889")
SET_SILENT = bytes.fromhex("010607E400010949")


def register_response(value):
    body = bytes((1, 3, 2, 0, value))
    return body + modbus_crc(body).to_bytes(2, "little")


class TestEncryptedChargingMode(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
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
            "bluetti_bt_lib.bluetooth.device_session.BluettiEncryption",
            side_effect=self.new_session,
        )
        factory.start()
        self.addCleanup(factory.stop)

    def new_session(self):
        self.crypto = BluettiEncryption()
        self.crypto.secure_aes_key = bytes(range(32))
        self.crypto.unsecure_aes_key = bytes(range(16))
        self.crypto.peer_pubkey = object()
        return self.crypto

    async def reply(self, uuid, payload):
        key = self.crypto.secure_aes_key
        self.sent.append(bytes(self.crypto.aes_decrypt(payload, key, None)))
        response = self.responses.pop(0)
        if response is None:
            return  # Simulate a dropped BLE notification.
        encrypted = self.crypto.aes_encrypt(response, key, None)
        notify = self.client.start_notify.await_args.args[1]
        for part in (encrypted[:1], encrypted[1:20], encrypted[20:]):
            await notify(1, bytearray(part))

    async def test_write_and_verify(self):
        for option, value in (("STANDARD", 0), ("silent", 1), (ChargingMode.TURBO, 2)):
            with self.subTest(option=option):
                self.sent.clear()
                echo = bytes(WriteableRegister(AC180P.CHARGING_MODE_REGISTER, value))
                self.responses = [register_response((value + 1) % 3), echo, register_response(value)]
                await self.writer.write(MODE, option)
                self.assertEqual(self.sent, [READ, echo, READ])
                self.assertFalse(self.responses)

    async def test_no_write_if_already_set(self):
        self.responses = [register_response(1)]
        await self.writer.write(MODE, 1)
        self.assertEqual(self.sent, [READ])

    async def test_reject_unsupported_commands_before_connecting(self):
        for option in ("CUSTOM", ChargingMode.CUSTOM, 3, True, 1.0, -1, "300W"):
            with self.assertRaises(ValueError):
                await self.writer.write(MODE, option)
        with self.assertRaises(ValueError):
            await self.writer.write(FieldName.CTRL_POWER_LIFTING.value, False)
        self.client.start_notify.assert_not_awaited()

    async def test_bad_crc_blocks_write(self):
        self.responses = [register_response(0)[:-1] + b"\x00"]
        with self.assertRaisesRegex(ValueError, "read response"):
            await self.writer.write(MODE, "SILENT")
        self.assertEqual(self.sent, [READ])
        self.client.stop_notify.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_wrong_echo_fails_without_retry(self):
        self.responses = [register_response(0), bytes(WriteableRegister(AC180P.CHARGING_MODE_REGISTER, 2))]
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            await self.writer.write(MODE, "SILENT")
        self.assertEqual(len(self.sent), 2)

    async def test_stale_readback_never_repeats_write(self):
        echo = bytes(WriteableRegister(AC180P.CHARGING_MODE_REGISTER, 1))
        self.responses = [register_response(0), echo] + [register_response(0)] * 3
        with self.assertRaisesRegex(ValueError, "Expected register"):
            await self.writer.write(MODE, "SILENT")
        self.assertEqual(self.sent, [READ, echo, READ, READ, READ])

    async def test_timeout_propagates_and_releases_lock(self):
        self.client.write_gatt_char.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.writer.write(MODE, "SILENT")
        self.assertFalse(self.writer.polling_lock.locked())
        self.client.disconnect.assert_awaited_once()


    async def test_captured_frames_and_delayed_application(self):
        self.responses = [STANDARD, SET_SILENT, STANDARD, SILENT]
        await self.writer.write(MODE, "silent")
        self.assertEqual(self.sent, [READ, SET_SILENT, READ, READ])

        self.sent.clear()
        self.responses = [SILENT, SET_STANDARD, STANDARD]
        await self.writer.write(MODE, "standard")
        self.assertEqual(self.sent, [READ, SET_STANDARD, READ])

    async def test_invalid_read_never_triggers_write(self):
        for prefix in ("0203020000", "0104020000", "0103010000", "018302"):
            body = bytes.fromhex(prefix)
            self.responses = [body + modbus_crc(body).to_bytes(2, "little")]
            self.sent.clear()
            with self.assertRaisesRegex(ValueError, "read response"):
                await self.writer.write(MODE, "silent")
            self.assertEqual(self.sent, [READ])

    async def test_unknown_device_mode_blocks_write(self):
        self.responses = [register_response(ChargingMode.CUSTOM.value)]
        with self.assertRaises(ValueError):
            await self.writer.write(MODE, "silent")
        self.assertEqual(self.sent, [READ])

    async def test_cancellation_releases_lock_and_subscription(self):
        self.client.write_gatt_char.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.writer.write(MODE, "silent")
        self.assertFalse(self.writer.polling_lock.locked())
        self.client.stop_notify.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_missing_write_acknowledgement_never_retries(self):
        self.responses = [STANDARD, None]
        with patch("bluetti_bt_lib.bluetooth.device_session.RESPONSE_TIMEOUT_SECONDS", 0.1):
            with self.assertRaises(asyncio.TimeoutError):
                await self.writer.write(MODE, "silent")

        self.assertEqual(self.sent, [READ, SET_SILENT])
        self.assertFalse(self.writer.polling_lock.locked())
        self.client.stop_notify.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()

    async def test_dc_on_captured_frames(self):
        read_dc = bytes.fromhex("010307DC00014484")
        enable_dc = bytes.fromhex("010607DC00018884")
        self.responses = [register_response(0), enable_dc, register_response(1)]
        await self.writer.write(FieldName.CTRL_DC.value, True)
        self.assertEqual(self.sent, [read_dc, enable_dc, read_dc])

    async def test_each_output_and_direction(self):
        for field, address in ((FieldName.CTRL_AC, 2011), (FieldName.CTRL_DC, 2012)):
            for enabled in (True, False):
                with self.subTest(field=field, enabled=enabled):
                    self.sent.clear()
                    read = bytes(ReadableRegisters(address, 1))
                    echo = bytes(WriteableRegister(address, int(enabled)))
                    self.responses = [
                        register_response(int(not enabled)), echo,
                        register_response(int(enabled)),
                    ]
                    await self.writer.write(field.value, enabled)
                    self.assertEqual(self.sent, [read, echo, read])

    async def test_output_rejects_ambiguous_inputs(self):
        for value in ("off", "on", 0, 1, None):
            with self.assertRaises(ValueError):
                await self.writer.write(FieldName.CTRL_AC.value, value)
        self.client.start_notify.assert_not_awaited()

    async def test_unknown_output_state_prevents_write(self):
        self.responses = [register_response(2)]
        with self.assertRaisesRegex(ValueError, "Invalid output state"):
            await self.writer.write(FieldName.CTRL_DC.value, True)
        self.assertEqual(len(self.sent), 1)

    async def test_unchanged_output_is_read_only(self):
        self.responses = [register_response(1)]
        await self.writer.write(FieldName.CTRL_AC.value, True)
        self.assertEqual(len(self.sent), 1)

    async def test_shutdown_is_a_single_command_without_readback(self):
        shutdown = bytes.fromhex("010607DD0001D944")
        self.responses = [shutdown]
        await self.writer.write(FieldName.CTRL_POWER_OFF.value, True)
        self.assertEqual(self.sent, [shutdown])

    async def test_shutdown_rejects_non_boolean_and_false(self):
        for value in (False, 1, "true", None):
            with self.assertRaises(ValueError):
                await self.writer.write(FieldName.CTRL_POWER_OFF.value, value)
        self.client.start_notify.assert_not_awaited()

    async def test_shutdown_without_echo_never_retries(self):
        self.responses = [None]
        with patch("bluetti_bt_lib.bluetooth.device_session.RESPONSE_TIMEOUT_SECONDS", 0.1):
            with self.assertRaises(asyncio.TimeoutError):
                await self.writer.write(FieldName.CTRL_POWER_OFF.value, True)
        self.assertEqual(self.sent, [bytes.fromhex("010607DD0001D944")])

    async def test_shutdown_rejects_wrong_echo(self):
        self.responses = [SET_STANDARD]
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            await self.writer.write(FieldName.CTRL_POWER_OFF.value, True)
        self.assertEqual(len(self.sent), 1)

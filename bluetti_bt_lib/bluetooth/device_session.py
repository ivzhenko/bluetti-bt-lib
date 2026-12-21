"""A single BLE notification subscription and its request/response state."""

import asyncio
import logging
from typing import Callable

import async_timeout
from bleak import BleakClient

from .encryption import AES_BLOCK_SIZE, BluettiEncryption, Message, MessageType
from ..const import NOTIFY_UUID, WRITE_UUID
from ..registers import DeviceRegister

LENGTH_BYTES = 2
MESSAGE_IV_BYTES = 4
RESPONSE_TIMEOUT_SECONDS = 5
CLEANUP_TIMEOUT_SECONDS = 5


class DeviceSession:
    """The caller owns the connection, polling lock and overall timeout."""

    def __init__(
        self,
        client: BleakClient,
        encrypted: bool,
        create_future: Callable[[], asyncio.Future],
    ):
        self.client = client
        self.encrypted = encrypted
        self.create_future = create_future
        self.logger = logging.getLogger(__name__)
        self.encryption = BluettiEncryption()
        self.encrypted_buffer = bytearray()
        self.ready = create_future()
        self.pending: asyncio.Future | None = None

    async def __aenter__(self):
        await self.client.start_notify(NOTIFY_UUID, self._notification_handler)
        try:
            self._mark_ready()
            await self.ready
            return self
        except BaseException:
            await self._close()
            raise

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self._close()

    async def _close(self) -> None:
        try:
            async with async_timeout.timeout(CLEANUP_TIMEOUT_SECONDS):
                await self.client.stop_notify(NOTIFY_UUID)
        except Exception as error:
            self.logger.warning("Failed to stop notifications: %s", error)
        finally:
            self.encryption.reset()
            self.encrypted_buffer.clear()

    def _mark_ready(self) -> None:
        if not self.ready.done() and (
            not self.encrypted or self.encryption.is_ready_for_commands
        ):
            self.ready.set_result(None)

    async def exchange(self, command: DeviceRegister) -> bytes:
        """Send once. A timeout never causes an automatic retransmission."""
        if self.pending is not None:
            raise RuntimeError("A BLE request is already pending")

        payload = bytes(command)
        if self.encrypted:
            if not self.encryption.is_ready_for_commands:
                raise RuntimeError("Encrypted session not ready")
            payload = self.encryption.aes_encrypt(
                payload, self.encryption.secure_aes_key, None
            )

        self.pending = self.create_future()
        try:
            await self.client.write_gatt_char(WRITE_UUID, payload)
            return await asyncio.wait_for(self.pending, RESPONSE_TIMEOUT_SECONDS)
        finally:
            self.pending.cancel()
            self.pending = None

    async def _notification_handler(self, _, data: bytearray) -> None:
        try:
            await self._receive(data)
        except Exception as error:
            target = self.pending if self.ready.done() else self.ready
            if target is not None and not target.done():
                target.set_exception(error)

    def _calculate_expected_encrypted_length(self, buffer: bytearray) -> int | None:
        """Calculate expected total length of an encrypted message."""
        if len(buffer) < LENGTH_BYTES:
            return None

        data_len = int.from_bytes(buffer[:LENGTH_BYTES], "big")
        _, iv = self.encryption.getKeyIv()
        header_size = LENGTH_BYTES
        if iv is None:
            header_size += MESSAGE_IV_BYTES

        padded_len = (
            (data_len + AES_BLOCK_SIZE - 1) // AES_BLOCK_SIZE
        ) * AES_BLOCK_SIZE

        return header_size + padded_len

    async def _receive(self, data: bytearray) -> None:
        """Handle bt data."""
        self.logger.debug("Got new data (%d bytes)", len(data))

        if self.encrypted:
            message = Message(data)

            if not self.encrypted_buffer and message.is_pre_key_exchange:
                message.verify_checksum()

                if message.type == MessageType.CHALLENGE:
                    challenge_response = self.encryption.msg_challenge(message)
                    await self.client.write_gatt_char(WRITE_UUID, challenge_response)
                    return

                if message.type == MessageType.CHALLENGE_ACCEPTED:
                    self.logger.debug("Challenge accepted")
                    return

                return

            if self.encryption.unsecure_aes_key is None:
                raise ValueError("Received encrypted message before key initialization")

            self.encrypted_buffer.extend(data)

            expected_len = self._calculate_expected_encrypted_length(
                self.encrypted_buffer
            )

            if expected_len is None:
                return

            if len(self.encrypted_buffer) < expected_len:
                self.logger.debug(
                    "Buffering fragment: %d/%d bytes",
                    len(self.encrypted_buffer),
                    expected_len,
                )
                return

            complete_message = bytes(self.encrypted_buffer[:expected_len])

            if len(self.encrypted_buffer) > expected_len:
                self.encrypted_buffer = self.encrypted_buffer[expected_len:]
            else:
                self.encrypted_buffer.clear()

            key, iv = self.encryption.getKeyIv()

            decrypted = Message(self.encryption.aes_decrypt(complete_message, key, iv))
            if decrypted.is_pre_key_exchange:
                decrypted.verify_checksum()

                if decrypted.type == MessageType.PEER_PUBKEY:
                    peer_pubkey_response = self.encryption.msg_peer_pubkey(decrypted)
                    await self.client.write_gatt_char(WRITE_UUID, peer_pubkey_response)
                    return

                if decrypted.type == MessageType.PUBKEY_ACCEPTED:
                    self.encryption.msg_key_accepted(decrypted)
                    self._mark_ready()
                    return

            # Handle as message
            data = decrypted.buffer

        if self.pending is not None and not self.pending.done():
            self.pending.set_result(bytes(data))

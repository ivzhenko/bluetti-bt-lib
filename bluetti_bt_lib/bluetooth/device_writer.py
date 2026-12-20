import asyncio
import logging
from typing import Any
import async_timeout
from bleak import BleakClient
from bleak.exc import BleakError

from .device_reader import DeviceReader, DeviceReaderConfig
from ..const import NOTIFY_UUID, WRITE_UUID
from ..devices.ac180p import AC180P
from ..enums import ChargingMode
from ..fields import FieldName
from ..registers import ReadableRegisters, WriteableRegister
from ..base_devices import BluettiDevice
from ..utils.privacy import mac_loggable


class DeviceWriterConfig:
    def __init__(self, timeout: int = 15, use_encryption: bool = False):
        self.timeout = timeout
        self.use_encryption = use_encryption


class DeviceWriter:
    def __init__(
        self,
        bleak_client: BleakClient,
        bluetti_device: BluettiDevice,
        config: DeviceWriterConfig = DeviceWriterConfig(),
        lock: asyncio.Lock = asyncio.Lock(),
    ):
        self.client = bleak_client
        self.bluetti_device = bluetti_device
        self.config = config
        self.polling_lock = lock

        self.logger = logging.getLogger(
            f"{__name__}.{mac_loggable(bleak_client.address).replace(':', '_')}"
        )

    async def write(self, field: str, value: Any):
        if self.config.use_encryption:
            return await self._write_charging_mode(field, value)

        available_fields = [f.name for f in self.bluetti_device.fields]
        if field not in available_fields:
            self.logger.error("Field not supported")
            return

        command = self.bluetti_device.build_write_command(field, value)

        if command is None:
            self.logger.error("Field is not writeable")
            return

        self.logger.debug("Writing to device register")

        async with self.polling_lock:
            try:
                async with async_timeout.timeout(self.config.timeout):
                    if not self.client.is_connected:
                        self.logger.debug("Connecting to device")
                        await self.client.connect()

                    self.logger.debug("Connected to device")

                    self.logger.debug("Writing command: %s", command)

                    await self.client.write_gatt_char(
                        WRITE_UUID,
                        bytes(command),
                    )

                    self.logger.debug("Write successful")

            except TimeoutError:
                self.logger.warning("Timeout")
                return None
            except BleakError as err:
                self.logger.warning("Bleak error: %s", err)
                return None
            except BaseException as err:
                self.logger.warning("Unknown error: %s", err)
                return None
            finally:
                await self.client.disconnect()
                self.logger.debug("Disconnected from device")


    async def _write_charging_mode(self, field: str, value: Any) -> None:
        """Only AC180P charging mode is enabled for encrypted writes."""
        if (
            not isinstance(self.bluetti_device, AC180P)
            or field != FieldName.CTRL_CHARGING_MODE.value
        ):
            raise ValueError("Encrypted writes support only AC180P charging mode")

        if isinstance(value, ChargingMode):
            value = value.name
        if isinstance(value, str):
            value = value.upper()
            if value not in ("STANDARD", "SILENT", "TURBO"):
                raise ValueError("Invalid AC180P charging mode")
        elif type(value) is not int or value not in (0, 1, 2):
            raise ValueError("Invalid AC180P charging mode")

        command = self.bluetti_device.build_write_command(field, value)
        if (
            not isinstance(command, WriteableRegister)
            or command.address != 2020
            or command.value not in (0, 1, 2)
        ):
            raise ValueError("Unexpected AC180P charging register")

        async with self.polling_lock:
            try:
                async with async_timeout.timeout(self.config.timeout):
                    if not self.client.is_connected:
                        await self.client.connect()
                    await self._write_and_verify(command)
            finally:
                await self.client.disconnect()

    async def _write_and_verify(self, command: WriteableRegister) -> None:
        # Reuse the reader's handshake, fragmentation and request/response handling.
        # A fresh reader keeps session keys and pending notifications local to this write.
        session = DeviceReader(
            self.client.address,
            self.bluetti_device,
            asyncio.get_running_loop().create_future,
            config=DeviceReaderConfig(use_encryption=True),
            ble_client=self.client,
        )
        session.client = self.client
        await self.client.start_notify(NOTIFY_UUID, session._notification_handler)
        try:
            while not session.encryption.is_ready_for_commands:
                await asyncio.sleep(0.05)

            read = ReadableRegisters(command.address, 1)
            if await self._read_mode(session, read) == command.value:
                return

            echo = await session._async_send_command(command, strict=True)
            # FC06 must echo the complete request, including address, value and CRC.
            if echo != bytes(command):
                raise ValueError("Invalid Modbus write acknowledgement for register 2020")

            # Allow delayed application, but never repeat a write on a missing reply.
            for delay in (0.25, 0.75, 1.0):
                await asyncio.sleep(delay)
                actual = await self._read_mode(session, read)
                if actual == command.value:
                    return
            raise ValueError(f"Expected charging mode {command.value}, got {actual}")
        finally:
            await self.client.stop_notify(NOTIFY_UUID)

    @staticmethod
    async def _read_mode(session: DeviceReader, read: ReadableRegisters) -> int:
        response = await session._async_send_command(read, strict=True)
        if (
            len(response) != read.response_size()
            or response[:3] != bytes((1, 3, 2))
            or not read.is_valid_response(response)
        ):
            raise ValueError("Invalid Modbus read response for register 2020")
        mode = int.from_bytes(read.parse_response(response), "big")
        if mode not in (0, 1, 2):
            raise ValueError(f"Unknown AC180P charging mode {mode}")
        return mode

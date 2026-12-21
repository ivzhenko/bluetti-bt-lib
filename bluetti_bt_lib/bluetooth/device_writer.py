import asyncio
import logging
from typing import Any
import async_timeout
from bleak import BleakClient
from bleak.exc import BleakError

from .device_session import CLEANUP_TIMEOUT_SECONDS, DeviceSession
from ..const import WRITE_UUID
from ..devices.ac180p import AC180P
from ..fields import FieldName
from ..registers import ReadableRegisters, WriteableRegister
from ..base_devices import BluettiDevice
from ..utils.privacy import mac_loggable


READBACK_DELAYS_SECONDS = (0.25, 0.75, 1.0)


class DeviceWriterConfig:
    def __init__(self, timeout: int = 15, use_encryption: bool = False):
        self.timeout = timeout
        self.use_encryption = use_encryption


class DeviceWriter:
    def __init__(
        self,
        bleak_client: BleakClient,
        bluetti_device: BluettiDevice,
        config: DeviceWriterConfig | None = None,
        lock: asyncio.Lock | None = None,
    ):
        self.client = bleak_client
        self.bluetti_device = bluetti_device
        self.config = config or DeviceWriterConfig()
        self.polling_lock = lock or asyncio.Lock()

        self.logger = logging.getLogger(
            f"{__name__}.{mac_loggable(bleak_client.address).replace(':', '_')}"
        )

    async def write(self, field: str, value: Any):
        if self.config.use_encryption:
            return await self._write_encrypted(field, value)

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
            except Exception as err:
                self.logger.warning("Unknown error: %s", err)
                return None
            finally:
                await self.client.disconnect()
                self.logger.debug("Disconnected from device")

    async def _write_encrypted(self, field: str, value: Any) -> None:
        if not isinstance(self.bluetti_device, AC180P):
            raise ValueError("Encrypted writes require AC180P")

        if field == FieldName.CTRL_CHARGING_MODE.value:
            address = AC180P.CHARGING_MODE_REGISTER
            requested = AC180P.charging_mode(value).value
        elif field == FieldName.CTRL_POWER_OFF.value:
            if value is not True:
                raise ValueError("Power off requires explicit True")
            address = AC180P.POWER_OFF_REGISTER
            requested = AC180P.SHUTDOWN_COMMAND
        elif field in AC180P.OUTPUT_REGISTERS:
            if not isinstance(value, bool):
                raise ValueError("AC180P output state must be a boolean")
            address = AC180P.OUTPUT_REGISTERS[field]
            requested = int(value)
        else:
            raise ValueError(f"Unsupported encrypted field: {field}")

        command = WriteableRegister(address, requested)
        async with self.polling_lock:
            try:
                async with async_timeout.timeout(self.config.timeout):
                    if not self.client.is_connected:
                        await self.client.connect()
                    async with DeviceSession(
                        self.client,
                        encrypted=True,
                        create_future=asyncio.get_running_loop().create_future,
                    ) as session:
                        if address == AC180P.POWER_OFF_REGISTER:
                            # One-shot command. A disconnect is not proof of shutdown.
                            command.validate_echo(await session.exchange(command))
                            return
                        await self._write_and_verify(session, command)
            finally:
                async with async_timeout.timeout(CLEANUP_TIMEOUT_SECONDS):
                    await self.client.disconnect()

    @staticmethod
    async def _read_setting(session: DeviceSession, address: int) -> int:
        request = ReadableRegisters(address, quantity=1)
        body = request.validated_body(await session.exchange(request))
        value = int.from_bytes(body, "big")
        if address == AC180P.CHARGING_MODE_REGISTER:
            return AC180P.charging_mode(value).value
        if value not in (0, 1):
            raise ValueError(f"Invalid output state at register {address}: {value}")
        return value

    async def _write_and_verify(
        self, session: DeviceSession, command: WriteableRegister
    ) -> None:
        if await self._read_setting(session, command.address) == command.value:
            return

        command.validate_echo(await session.exchange(command))

        # Allow delayed application without ever repeating a write.
        for delay in READBACK_DELAYS_SECONDS:
            await asyncio.sleep(delay)
            actual = await self._read_setting(session, command.address)
            if actual == command.value:
                return

        raise ValueError(
            f"Expected register {command.address} to be {command.value}, got {actual}"
        )

import asyncio
import logging
import async_timeout
from typing import Any, Callable, List
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .device_session import DeviceSession, CLEANUP_TIMEOUT_SECONDS
from ..base_devices import BluettiDevice
from ..registers import ReadableRegisters
from ..utils.privacy import mac_loggable


PACK_SETTLE_SECONDS = 3


class DeviceReaderConfig:
    def __init__(self, timeout: int = 60, use_encryption: bool = False):
        self.timeout = timeout
        self.use_encryption = use_encryption


class DeviceReader:
    def __init__(
        self,
        mac: str,
        bluetti_device: BluettiDevice,
        future_builder_method: Callable[[], asyncio.Future[Any]],
        config: DeviceReaderConfig | None = None,
        lock: asyncio.Lock | None = None,
        ble_client: BleakClient | None = None,
    ):
        self.mac = mac
        self.bluetti_device = bluetti_device
        self.create_future = future_builder_method
        self.config = config or DeviceReaderConfig()
        self.polling_lock = lock or asyncio.Lock()

        self.ble_client = ble_client
        """Used for unittests"""

        self.logger = logging.getLogger(
            f"{__name__}.{mac_loggable(mac).replace(':', '_')}"
        )

        self.device = None
        self.client = None

    async def read(
        self, only_registers: List[ReadableRegisters] | None = None, raw: bool = False
    ) -> dict | None:

        registers = self.bluetti_device.get_polling_registers()
        pack_registers = self.bluetti_device.get_pack_polling_registers()

        if only_registers is not None:
            registers = only_registers
            pack_registers = []

        parsed_data: dict = {}

        self.logger.debug("Reading device registers")

        async with self.polling_lock:
            try:
                async with async_timeout.timeout(self.config.timeout):
                    self.logger.debug("Searching for device")

                    if self.ble_client:
                        self.device = None
                    else:
                        self.device = await BleakScanner.find_device_by_address(
                            self.mac, timeout=5
                        )

                        if self.device is None:
                            self.logger.error("Device not found")
                            return

                    self.logger.debug("Connecting to device")

                    if self.ble_client:
                        self.client = self.ble_client
                    else:
                        self.client = await establish_connection(
                            BleakClientWithServiceCache,
                            self.device,
                            self.device.name or "Unknown Device",
                            max_attempts=10,
                        )

                    self.logger.debug("Connected to device")

                    async with DeviceSession(
                        self.client, self.config.use_encryption, self.create_future
                    ) as session:
                        parsed_data.update(
                            await self._read_registers(session, registers, raw)
                        )
                        if pack_registers:
                            for pack in range(1, self.bluetti_device.max_packs + 1):
                                selector = self.bluetti_device.get_pack_selector(pack)
                                await session.exchange(selector)
                                await asyncio.sleep(PACK_SETTLE_SECONDS)
                                parsed_data.update(
                                    await self._read_registers(
                                        session, pack_registers, raw, pack
                                    )
                                )

            except TimeoutError:
                self.logger.warning("Timeout")
                return None
            except BleakError as err:
                self.logger.warning("Bleak error: %s", err)
                return None
            except Exception as err:
                self.logger.warning("Unknown error %s", err)
                return None
            finally:
                if self.client:
                    async with async_timeout.timeout(CLEANUP_TIMEOUT_SECONDS):
                        await self.client.disconnect()
                    self.client = None

            return parsed_data or None

    async def _read_registers(
        self,
        session: DeviceSession,
        registers: List[ReadableRegisters],
        raw: bool,
        pack: int | None = None,
    ) -> dict:
        result = {}
        for register in registers:
            address = register.starting_address
            body = register.parse_response(await session.exchange(register))
            if raw:
                result[address] = body
            elif pack is None:
                result.update(self.bluetti_device.parse(address, body))
            else:
                result.update(self.bluetti_device.parse(address, body, pack_num=pack))
        return result

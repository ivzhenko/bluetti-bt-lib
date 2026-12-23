import struct

from ..base_devices import BaseDeviceV2
from ..enums import ChargingMode
from ..registers import ReadableRegisters
from ..fields import DeviceField, FieldName, UIntField, SwitchField, SelectField, DecimalField


class BatteryEstimateField(DeviceField):
    """AC180P reports the same estimate in both time words. Status selects its meaning."""

    STATUS_REGISTER = 103
    EMPTY_REGISTER = 105
    CHARGING = 1
    DISCHARGING = 2
    MINUTES_PER_HOUR = 60
    INVALID_MINUTES = 0xFFFF

    def __init__(self, name: FieldName):
        super().__init__(
            name,
            self.STATUS_REGISTER,
            self.EMPTY_REGISTER - self.STATUS_REGISTER + 1,
        )

    def parse(self, data: bytes) -> float | int | None:
        status, to_full, to_empty = struct.unpack(">HHH", data)
        if self.name == FieldName.TIME_TO_FULL.value:
            if status == self.CHARGING and to_full != self.INVALID_MINUTES:
                return to_full
        elif status == self.DISCHARGING and to_empty != self.INVALID_MINUTES:
            # TIME_REMAINING is expressed in hours across this library.
            return to_empty / self.MINUTES_PER_HOUR
        return None


class AC180P(BaseDeviceV2):
    OUTPUT_REGISTERS = {
        FieldName.CTRL_AC.value: 2011,
        FieldName.CTRL_DC.value: 2012,
    }
    POWER_OFF_REGISTER = 2013
    SHUTDOWN_COMMAND = 1
    CHARGING_MODE_REGISTER = 2020
    SUPPORTED_CHARGING_MODES = (
        ChargingMode.STANDARD,
        ChargingMode.SILENT,
        ChargingMode.TURBO,
    )

    @classmethod
    def charging_mode(cls, value: ChargingMode | str | int) -> ChargingMode:
        """Normalize public input and validate values reported by the device."""
        if isinstance(value, str):
            mode = ChargingMode.__members__.get(value.upper())
        elif type(value) is int:
            mode = ChargingMode(value)
        else:
            mode = value

        if not isinstance(mode, ChargingMode) or mode not in cls.SUPPORTED_CHARGING_MODES:
            raise ValueError(f"Invalid AC180P charging mode: {value!r}")
        return mode

    def __init__(self):
        estimate = BatteryEstimateField(FieldName.TIME_REMAINING)
        super().__init__(
            [
                estimate,
                BatteryEstimateField(FieldName.TIME_TO_FULL),
                UIntField(FieldName.DC_OUTPUT_POWER, 140),
                UIntField(FieldName.AC_OUTPUT_POWER, 142),
                UIntField(FieldName.DC_INPUT_POWER, 144),
                UIntField(FieldName.AC_INPUT_POWER, 146),
                DecimalField(FieldName.AC_INPUT_VOLTAGE, 1314, 1),
                SwitchField(FieldName.CTRL_AC, self.OUTPUT_REGISTERS[FieldName.CTRL_AC.value]),
                SwitchField(FieldName.CTRL_DC, self.OUTPUT_REGISTERS[FieldName.CTRL_DC.value]),
                SelectField(
                    FieldName.CTRL_CHARGING_MODE,
                    self.CHARGING_MODE_REGISTER,
                    ChargingMode,
                ),
                SwitchField(FieldName.CTRL_POWER_LIFTING, 2021),
            ],
        )

        # Extend the existing SOC read instead of introducing another BLE round trip.
        soc = next(field for field in self.fields if field.name == FieldName.BATTERY_SOC.value)
        self.polling_registers = [
            ReadableRegisters(soc.address, soc.size + estimate.size)
            if request.starting_address == soc.address else request
            for request in self.polling_registers
            if request.starting_address != estimate.address
        ]

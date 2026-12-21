from ..base_devices import BaseDeviceV2
from ..enums import ChargingMode
from ..fields import FieldName, UIntField, SwitchField, SelectField, DecimalField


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
        super().__init__(
            [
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

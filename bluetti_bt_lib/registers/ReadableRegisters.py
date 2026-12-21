import struct

from . import DeviceRegister, RegisterAction


class ReadableRegisters(DeviceRegister):
    def __init__(self, starting_address: int, quantity: int):
        super().__init__(
            RegisterAction.READ, struct.pack("!HH", starting_address, quantity)
        )
        self.starting_address = starting_address
        self.quantity = quantity

    def response_size(self):
        # 3 byte header
        # each returned field is actually 2 bytes (16-bit word)
        # 2 byte crc
        return 2 * self.quantity + 5

    def parse_response(self, response: bytes):
        return bytes(response[3:-2])

    def validated_body(self, response: bytes) -> bytes:
        """Check device, function, payload length and CRC before decoding."""
        expected_header = bytes(self)[:2] + bytes([self.quantity * 2])
        if (
            len(response) != self.response_size()
            or not response.startswith(expected_header)
            or not self.is_valid_response(response)
        ):
            raise ValueError(f"Invalid Modbus read response for register {self.starting_address}")
        return self.parse_response(response)

    def __repr__(self):
        return f"ReadableRegisters(starting_address={self.starting_address}, quantity={self.quantity})"

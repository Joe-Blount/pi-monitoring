"""Victron VE.Direct HEX frames: building, checking and reading them.

A frame is a colon, one command nibble, the data as pairs of uppercase hex
digits, a check byte and a newline. The command nibble and every data byte
and the check byte add up to 0x55 modulo 256. Numbers are little endian. A
reply to a Get or a Set repeats the command, the register, a flags byte, and
for a Get the value.

This module only builds and reads frames. It opens no port. The text driver
stays read only: a caller that wants to change a setting builds the frame
here and sends it through its own exclusive port.
"""

PING, APP_VERSION, PRODUCT_ID, RESTART, GET, SET, ASYNC = (
    0x1, 0x3, 0x4, 0x6, 0x7, 0x8, 0xA)

#: Register numbers. The scale of each value is in the charger's own
#: protocol document: times and voltages are hundredths, currents tenths.
ABSORPTION_TIME_LIMIT = 0xEDFB
ABSORPTION_VOLTAGE = 0xEDF7
FLOAT_VOLTAGE = 0xEDF6
BATTERY_TYPE = 0xEDF1
ADAPTIVE_MODE = 0xEDFE
TAIL_CURRENT = 0xEDE7
REBULK_OFFSET = 0xED2E
BATTERY_MAX_CURRENT = 0xEDF0
DEVICE_STATE = 0x0201

#: A reply that carries this payload means the charger could not read the
#: frame.
FRAMING_ERROR = 0xAAAA

#: What a Get reply says about the register, in the flags byte.
FLAG_UNKNOWN_ID = 0x01
FLAG_NOT_SUPPORTED = 0x02
FLAG_PARAMETER_ERROR = 0x04


class HexError(ValueError):
    """A frame that is not a well formed HEX frame."""


def _check(command, data):
    return (0x55 - command - sum(data)) & 0xFF


def frame(command, data=b""):
    """The bytes to send for one command, newline included."""
    body = bytes(data)
    check = _check(command, body)
    return (":%X%s%02X\n" % (command, body.hex().upper(), check)).encode("ascii")


def get(register):
    """A Get for one register."""
    return frame(GET, register.to_bytes(2, "little") + b"\x00")


def set_value(register, value, size):
    """A Set of one register to an unsigned value of `size` bytes."""
    return frame(SET, register.to_bytes(2, "little") + b"\x00"
                 + int(value).to_bytes(size, "little"))


def ping():
    return frame(PING)


def parse(line):
    """Read one frame. Returns (command, payload bytes). Raises HexError."""
    text = line.strip()
    if isinstance(text, bytes):
        text = text.decode("ascii", "replace")
    if not text.startswith(":") or len(text) < 2:
        raise HexError("not a HEX frame")
    digits = text[2:]
    if len(digits) % 2 or any(c not in "0123456789ABCDEF" for c in digits):
        raise HexError("the frame is not whole uppercase hex pairs")
    try:
        command = int(text[1], 16)
    except ValueError:
        raise HexError("the command is not a hex digit")
    raw = bytes.fromhex(digits)
    if not raw:
        raise HexError("the frame has no check byte")
    data, check = raw[:-1], raw[-1]
    if _check(command, data) != check:
        raise HexError("the check byte is wrong")
    return command, data


def get_reply(command, payload):
    """Read a reply to a Get: (register, flags, value bytes)."""
    if command != GET or len(payload) < 3:
        raise HexError("not a reply to a Get")
    register = int.from_bytes(payload[0:2], "little")
    return register, payload[2], payload[3:]


def unsigned(value_bytes):
    return int.from_bytes(value_bytes, "little")

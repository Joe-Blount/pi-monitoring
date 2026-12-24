"""Victron VE.Direct text protocol.

19200 8N1. The controller transmits unprompted about once a second. The only
thing ever written to it is a HEX Get frame, which asks for a setting and
changes nothing, so nothing here can change a charge setting.

HEX replies arrive between the text frames. The frame parser hands each one
to a callback and keeps it out of the text checksum.

A frame is a run of ``label<TAB>value<CR><LF>`` lines ending with a Checksum
field. It is valid when every byte in it, separators and the checksum byte
included, sums to zero modulo 256.

The frame is parsed byte-wise rather than by lines. The checksum value is a
single raw byte which can itself be a carriage return, line feed or tab, so
reading by lines splits a frame apart roughly once every 85 frames. That is
frequent enough to look like an intermittent hardware fault and rare enough to
survive a casual test, which is why it has its own fixtures.

The ``I`` field is the charger's own output current, not net battery current.
It reports production, reads zero at night while loads are running, and cannot
be used to measure consumption. Consumption needs a shunt.
"""

import time

from ..duration import seconds as _seconds
from .base import Driver, DriverError, required

DEFAULT_BAUD = 19200

# -- HEX frames ---------------------------------------------------------------
# A frame is a colon, one command nibble, the data as pairs of uppercase hex
# digits, a check byte and a newline. The command nibble, every data byte and
# the check byte add up to 0x55 modulo 256. Numbers are little endian. A reply
# to a Get repeats the command, the register and a flags byte, then the value.
# Only Get frames are ever sent. Nothing here builds a Set.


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


def _hex_check(command, data):
    return (0x55 - command - sum(data)) & 0xFF


def hex_frame(command, data=b""):
    """The bytes to send for one command, newline included."""
    body = bytes(data)
    check = _hex_check(command, body)
    return (":%X%s%02X\n" % (command, body.hex().upper(), check)).encode("ascii")


def hex_get(register):
    """A Get for one register."""
    return hex_frame(GET, register.to_bytes(2, "little") + b"\x00")


def hex_ping():
    return hex_frame(PING)


def hex_parse(line):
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
    if _hex_check(command, data) != check:
        raise HexError("the check byte is wrong")
    return command, data


def hex_get_reply(command, payload):
    """Read a reply to a Get: (register, flags, value bytes)."""
    if command != GET or len(payload) < 3:
        raise HexError("not a reply to a Get")
    register = int.from_bytes(payload[0:2], "little")
    return register, payload[2], payload[3:]


def hex_unsigned(value_bytes):
    return int.from_bytes(value_bytes, "little")


CHARGE_STATE = {
    0: "off", 2: "fault", 3: "bulk", 4: "absorption", 5: "float",
    6: "storage", 7: "equalize_manual", 245: "starting_up",
    246: "repeated_absorption", 247: "auto_equalize", 248: "battery_safe",
    252: "external_control",
}

TRACKER = {0: "off", 1: "limited", 2: "mppt_active"}

#: The charger settings that are read and published, as
#: (field, register, bytes, divisor, signed). A divisor of 1 keeps the raw
#: number. Only the settings that decide how the battery is charged.
SETTINGS = (
    ("cfg_absorption_voltage_v", ABSORPTION_VOLTAGE, 2, 100.0, False),
    ("cfg_float_voltage_v", FLOAT_VOLTAGE, 2, 100.0, False),
    ("cfg_equalisation_voltage_v", 0xEDF4, 2, 100.0, False),
    ("cfg_absorption_time_h", ABSORPTION_TIME_LIMIT, 2, 100.0, False),
    ("cfg_max_charge_a", BATTERY_MAX_CURRENT, 2, 10.0, False),
    ("cfg_tail_current_a", TAIL_CURRENT, 2, 10.0, False),
    ("cfg_rebulk_offset_v", REBULK_OFFSET, 2, 100.0, False),
    ("cfg_temp_compensation_mv_k", 0xEDF2, 2, 100.0, True),
    ("cfg_battery_type", BATTERY_TYPE, 1, 1.0, False),
    ("cfg_adaptive_mode", ADAPTIVE_MODE, 1, 1.0, False),
    ("cfg_auto_equalisation", 0xEDFD, 1, 1.0, False),
)


#: A real frame is about 200 bytes. Anything far past that means the stream is
#: not VE.Direct at all: the wrong baud rate, or a noisy line, where stray tabs
#: and newlines make fields that never end in a Checksum label.
MAX_FRAME_BYTES = 1024

#: How much longer than its own deadline a caller is allowed before the
#: reader stops it outright. A backstop, deliberately looser than the
#: caller's limit: a caller that can see what is wrong reports it better
#: than this can. read() counts the frames that failed their checksum, and
#: check() says how many were seen. Those messages are worth keeping, so
#: this only fires where the caller never gets a frame to notice on.
TOTAL_LIMIT_FACTOR = 3.0


def frames(source, stop_when_empty=False, idle_limit=None, clock=time.monotonic,
           max_frame_bytes=MAX_FRAME_BYTES, total_limit=None, on_hex=None):
    """Yield ``(fields, checksum_ok)`` for each frame read from `source`.

    `source` is anything with ``read(1)`` returning bytes: a serial port in
    production, a byte stream in tests. A serial port returns an empty result
    on timeout, which is normal and simply means wait; a test stream returns
    empty at the end of its data, which is why `stop_when_empty` exists.

    `idle_limit` is the number of seconds of silence after which this gives up
    rather than waiting forever. Without it a connected cable with a dark
    controller, or a by-id path that resolves to a different adapter, produces
    a reader that blocks indefinitely: a check that never returns, an install
    script that stops with no message, and a long-lived child that emits
    nothing and never exits, so nothing restarts it.

    `total_limit` is the number of seconds this will spend in total,
    whatever arrives. It exists because `idle_limit` only measures silence,
    and every byte received resets it. A stream that trickles bytes without
    ever completing a frame is therefore never idle, so a caller checking
    its own deadline between yields never gets a yield to check it on, and a
    bounded read runs for as long as the bytes keep coming. Only callers
    that are meant to return pass this: a resident stream is supposed to run
    for ever and must not.

    A frame that grows past `max_frame_bytes` is abandoned and reported as
    invalid. Otherwise a stream that is not VE.Direct accumulates fields
    without limit, silently, on a machine with a few hundred megabytes.

    A line that starts with a colon between fields is a HEX frame. It is given
    to `on_hex` and is not part of the text frame or its checksum.
    """
    hex_line = None
    fields = {}
    total = 0
    label = bytearray()
    value = bytearray()
    in_value = False
    frame_bytes = 0
    started = clock()
    last_progress = started

    def restart():
        return {}, 0, bytearray(), bytearray(), False, 0

    while True:
        # Checked on every byte, not between frames. A caller cannot enforce
        # a deadline it is never given the chance to test.
        if total_limit is not None and clock() - started > total_limit:
            raise DriverError(
                "stopped after %gs: bytes kept arriving but no complete frame "
                "did. The port may be carrying something that is not VE.Direct"
                % total_limit)
        byte = source.read(1)
        if not byte:
            if stop_when_empty:
                return
            if idle_limit is not None and clock() - last_progress > idle_limit:
                raise DriverError(
                    "no complete frame in %gs. The controller may be off, or "
                    "the port may not be the one it is on" % idle_limit)
            continue

        last_progress = clock()
        if hex_line is not None:
            if byte == b"\n":
                line, hex_line = bytes(hex_line), None
                if on_hex is not None:
                    on_hex(line)
            elif len(hex_line) < 64:
                hex_line += byte
            else:
                hex_line = None
            continue
        if byte == b":" and not in_value and not label:
            hex_line = bytearray(byte)
            continue
        total = (total + byte[0]) % 256
        frame_bytes += 1
        if frame_bytes > max_frame_bytes:
            yield ({k.decode("ascii", "replace"): v.decode("ascii", "replace")
                    for k, v in fields.items()}, False)
            fields, total, label, value, in_value, frame_bytes = restart()
            continue

        if not in_value:
            if byte == b"\t":
                in_value = True
            elif byte in (b"\r", b"\n"):
                label.clear()
            else:
                label += byte
            continue

        if label == b"Checksum":
            # The checksum value is exactly one raw byte, already counted
            # above. Whatever it happens to be, including CR, LF or TAB, it
            # ends the frame.
            yield (
                {k.decode("ascii", "replace"): v.decode("ascii", "replace")
                 for k, v in fields.items()},
                total == 0,
            )
            fields, total, in_value = {}, 0, False
            frame_bytes = 0
            label.clear()
            value.clear()
            continue

        if byte == b"\n":
            fields[bytes(label)] = bytes(value)
            label.clear()
            value.clear()
            in_value = False
        elif byte != b"\r":
            value += byte


def normalize(raw):
    """Turn the raw strings of one frame into useful units."""

    def whole(key):
        try:
            return int(raw[key])
        except (KeyError, TypeError, ValueError):
            return None

    def scaled(key, factor):
        value = whole(key)
        return None if value is None else round(value * factor, 3)

    out = {
        "battery_volts": scaled("V", 0.001),
        "battery_amps": scaled("I", 0.001),
        "pv_volts": scaled("VPV", 0.001),
        "pv_watts": whole("PPV"),
        "charge_state": CHARGE_STATE.get(whole("CS"), "cs_%s" % raw.get("CS")),
        # The same, as its number. A controller reads numbers only, and
        # this is the one a rule about the charge state can name.
        "charge_state_code": whole("CS"),
        "tracker": TRACKER.get(whole("MPPT"), "mppt_%s" % raw.get("MPPT")),
        "error": whole("ERR"),
        "yield_total_kwh": scaled("H19", 0.01),
        "yield_today_kwh": scaled("H20", 0.01),
        "max_power_today_watts": whole("H21"),
        "yield_yesterday_kwh": scaled("H22", 0.01),
        "max_power_yesterday_watts": whole("H23"),
        "day_sequence": whole("HSDS"),
    }

    # OR is a bitmask the controller reports in hex. Keep the hex so it can be
    # read against Victron's table, and the number so it can be alerted on.
    off_reason = raw.get("OR")
    if off_reason:
        out["off_reason"] = off_reason
        if off_reason.lower().startswith("0x"):
            try:
                out["off_reason_code"] = int(off_reason, 16)
            except ValueError:
                pass

    if out["battery_volts"] is not None and out["battery_amps"] is not None:
        out["battery_watts"] = round(out["battery_volts"] * out["battery_amps"], 1)

    # Panel current is not reported: there is no IL or IPV field. Derive it,
    # guarded against the night, when the array sits at zero volts and a plain
    # division would produce a value InfluxDB cannot store.
    if out["pv_volts"] is not None and out["pv_watts"] is not None:
        out["pv_amps"] = (
            round(out["pv_watts"] / out["pv_volts"], 2) if out["pv_volts"] > 0 else 0.0
        )

    return out


def identity(raw):
    """The fields that describe the controller rather than its state."""
    return {key: raw[key] for key in ("PID", "FW", "SER#") if key in raw}


class VedirectDriver(Driver):
    """Read a Victron charge controller over its VE.Direct cable."""

    description = "Victron VE.Direct charge controller"
    modes = ("resident", "poll")

    def __init__(self, name, params, tags):
        Driver.__init__(self, name, params, tags)
        self.port = required(self.params, "port", name)
        self.baud = int(self.params.get("baud", DEFAULT_BAUD))
        self.read_timeout = float(self.params.get("read_timeout", 2))
        # Below telegraf's exec timeout on purpose. At or above it, a silent
        # controller makes the whole poll run time out, and telegraf then
        # discards every other device's output for that interval.
        self.frame_timeout = float(self.params.get("frame_timeout", 12))
        self._serial = None
        # How often the charger's settings are asked for, and how long a
        # setting that stopped being answered is still published. 0 turns the
        # asking off.
        self.settings_every = _seconds(self.params.get("settings_every", "10m"))
        self._settings = {}
        self._to_ask = []
        self._next_round = 0.0

    def _heard(self, line):
        """Keep the value from one HEX reply to a Get, if it is a setting."""
        try:
            command, payload = hex_parse(line)
            register, flags, value = hex_get_reply(command, payload)
        except HexError:
            return
        if flags:
            return
        for field, reg, size, divisor, signed in SETTINGS:
            if reg == register and len(value) == size:
                number = int.from_bytes(value, "little", signed=signed)
                self._settings[field] = (number / divisor, time.monotonic())

    def _ask_next(self, now):
        """Send one Get, a second apart, until every setting was asked for."""
        if not self.settings_every:
            return
        if not self._to_ask and now >= self._next_round:
            self._to_ask = [reg for _, reg, _, _, _ in SETTINGS]
            self._next_round = now + self.settings_every
        if self._to_ask:
            try:
                self._serial.write(hex_get(self._to_ask.pop(0)))
            except Exception:
                self._to_ask = []

    def _settings_now(self, now):
        stale = self.settings_every * 3
        return {field: value for field, (value, at) in self._settings.items()
                if now - at <= stale}

    def _open(self):
        """Open the port, lazily, so importing this module needs no hardware."""
        if self._serial is not None:
            return self._serial
        try:
            import serial
        except ImportError:
            raise DriverError(
                "the vedirect driver needs pyserial (apt install python3-serial)")
        try:
            # Exclusive: if telegraf already holds this port, a manual run
            # must fail saying so rather than both readers seeing torn frames,
            # which looks exactly like a cable fault.
            self._serial = serial.Serial(self.port, self.baud,
                                         timeout=self.read_timeout,
                                         exclusive=True)
        except Exception as exc:
            raise DriverError("cannot open %s: %s" % (self.port, exc))
        return self._serial

    def read(self):
        """Return the first checksum-valid frame, or fail saying why.

        A frame failing its checksum is not an error on its own: the line is
        noisy and the controller simply sends another. Running out of time
        waiting for a good one is an error.
        """
        deadline = time.monotonic() + self.frame_timeout
        bad = 0
        for raw, ok in frames(
                self._open(), idle_limit=self.frame_timeout,
                total_limit=self.frame_timeout * TOTAL_LIMIT_FACTOR):
            if ok:
                return normalize(raw)
            bad += 1
            if time.monotonic() > deadline:
                raise DriverError(
                    "no valid frame from %s in %gs (%d failed the checksum)"
                    % (self.port, self.frame_timeout, bad))
        raise DriverError("the port %s stopped sending" % self.port)

    def stream(self):
        """Yield readings as frames arrive, thinned to the wanted rate.

        Frames arrive about once a second. Publishing every one would store
        thirty times the data for no extra information, so only the newest
        frame in each window is emitted. Thinning happens here rather than by
        sleeping, because the port must keep being drained: a serial buffer
        that is not read fills up and the frames that come back afterwards are
        stale and truncated.

        Frames that fail their checksum are counted and dropped. A noisy line
        is normal and the controller simply sends another; only a long run of
        them is worth reporting.

        The window is measured on the monotonic clock. The wall clock can
        step backward when it is set, and a window measured on it would then
        publish nothing until the clock caught up again.
        """
        emit_every = _seconds(self.params.get("emit_every", 30))

        last_emit = None
        since_good = 0
        for raw, ok in frames(self._open(), idle_limit=self.frame_timeout,
                              on_hex=self._heard):
            if not ok:
                since_good += 1
                if since_good and since_good % 100 == 0:
                    raise DriverError(
                        "%d consecutive frames failed the checksum on %s"
                        % (since_good, self.port))
                continue
            since_good = 0

            now = time.monotonic()
            self._ask_next(now)
            if last_emit is not None and now - last_emit < emit_every:
                continue
            last_emit = now
            reading = normalize(raw)
            reading.update(self._settings_now(now))
            yield reading

    def check(self):
        """Confirm the controller is there and talking, without a full read."""
        limit = min(self.frame_timeout, 10)
        deadline = time.monotonic() + limit
        seen = 0
        for raw, ok in frames(self._open(), idle_limit=limit,
                              total_limit=limit * TOTAL_LIMIT_FACTOR):
            seen += 1
            if ok:
                bits = identity(raw)
                detail = ", ".join("%s=%s" % kv for kv in sorted(bits.items()))
                return "frame received%s" % (" (%s)" % detail if detail else "")
            if time.monotonic() > deadline:
                break
        raise DriverError(
            "%s: %d frame(s) seen, none valid. Check the cable and that nothing"
            " else holds the port" % (self.port, seen))

    def raw(self):
        """Return one frame's unparsed fields, for bringing up a new cable."""
        for fields, ok in frames(
                self._open(), idle_limit=self.frame_timeout,
                total_limit=self.frame_timeout * TOTAL_LIMIT_FACTOR):
            return {"checksum_ok": ok, "fields": fields}
        raise DriverError("no data from %s" % self.port)

    def close(self):
        if self._serial is not None:
            try:
                self._serial.close()
            finally:
                self._serial = None

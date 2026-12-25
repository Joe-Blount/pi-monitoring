"""Victron VE.Direct text protocol.

19200 8N1. The controller transmits unprompted about once a second. Two kinds
of frame are ever written to it. A HEX Get asks for a setting and changes
nothing. A HEX Set of the absorption time limit is the one change this driver
can make. It is sent only when the load controller asks for it in a request
file, and only under the rules of the write channel below. No other Set can
be built here.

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

import json
import math
import os
import stat
import sys
import time

from ..duration import seconds as _seconds
from .base import Driver, DriverError, required

DEFAULT_BAUD = 19200

# -- HEX frames ---------------------------------------------------------------
# A frame is a colon, one command nibble, the data as pairs of uppercase hex
# digits, a check byte and a newline. The command nibble, every data byte and
# the check byte add up to 0x55 modulo 256. Numbers are little endian. A reply
# to a Get or a Set repeats the command, the register and a flags byte, then
# the value. Get frames are sent to read the settings. The one Set this module
# can build is hex_set_absorption_time, which names one register only.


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


#: The bounds of an absorption time this driver will write, in hours and in
#: the hundredths of an hour the register holds.
MIN_ABSORPTION_HOURS, MAX_ABSORPTION_HOURS = 1.0, 10.0
MIN_ABSORPTION_HUNDREDTHS, MAX_ABSORPTION_HUNDREDTHS = 100, 1000


def hex_set_absorption_time(hundredths):
    """The one Set this driver can build: the absorption time limit.

    The register is written into this function and is not an argument, so
    no other setting can be named. A value that is not a whole number of
    hundredths of an hour from MIN_ABSORPTION_HOURS to MAX_ABSORPTION_HOURS
    is refused, whatever the caller passes.
    """
    if (isinstance(hundredths, bool) or not isinstance(hundredths, int)
            or not MIN_ABSORPTION_HUNDREDTHS <= hundredths
            <= MAX_ABSORPTION_HUNDREDTHS):
        raise HexError(
            "an absorption time is a whole number of hundredths of an hour "
            "from %d to %d, found %r" % (MIN_ABSORPTION_HUNDREDTHS,
                                         MAX_ABSORPTION_HUNDREDTHS,
                                         hundredths))
    return hex_frame(SET, ABSORPTION_TIME_LIMIT.to_bytes(2, "little") + b"\x00"
                     + hundredths.to_bytes(2, "little"))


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


def _hex_reply(command, payload, wanted, name):
    if command != wanted or len(payload) < 3:
        raise HexError("not a reply to a %s" % name)
    register = int.from_bytes(payload[0:2], "little")
    return register, payload[2], payload[3:]


def hex_get_reply(command, payload):
    """Read a reply to a Get: (register, flags, value bytes)."""
    return _hex_reply(command, payload, GET, "Get")


def hex_set_reply(command, payload):
    """Read the echo of a Set: (register, flags, value bytes)."""
    return _hex_reply(command, payload, SET, "Set")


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


# -- the write channel --------------------------------------------------------
# The load controller is another process, and this driver holds the port
# alone, so a change to the charger goes through a request file. The
# controller writes it by temp and rename:
#
#   {"id": <int>, "absorption_time_hours": <number>,
#    "boot_id": <the kernel's boot id>, "monotonic": <seconds>}
#
# The boot id and the monotonic seconds say when the request was written,
# the way monitoring.control.files stamps a reading. The stream looks at the
# file about once a second, between frames. Every rule here is enforced by
# the driver, whatever the request says:
#
# - the absorption time limit is the only register a Set can name;
# - the value is from MIN_ABSORPTION_HOURS to MAX_ABSORPTION_HOURS, or the
#   request is refused;
# - a request is judged only on the battery type and the absorption time
#   read from the charger after it fell due, and a Set is sent only for the
#   user defined battery type and a time at least MIN_ABSORPTION_CHANGE away
#   from the request;
# - a request written in another boot, or more than MAX_REQUEST_AGE_SECONDS
#   before its Set would go out, is skipped;
# - two Set frames are at least MIN_WRITE_GAP_SECONDS apart;
# - the Set is echoed and then read back with a Get, and a write that is not
#   confirmed is failed and never sent again for the same id.
#
# Each id is handled once, in the order the ids rise. A refused request does
# not use up its id, so a request that corrects it can carry the same one.

#: The battery type a charger reports when its settings are user defined.
#: Under a preset the charger echoes a Set and does not apply it, so none
#: is sent.
USER_DEFINED_BATTERY = 255

#: A request closer than this to the charger's own setting is not written,
#: in hundredths of an hour: 0.02 h.
MIN_ABSORPTION_CHANGE = 2

#: The least time between two Set frames, whatever the request file says.
#: It is counted from the start of the stream as well, so a driver that
#: restarts cannot write any sooner. The charger keeps its settings in flash,
#: and a controller that asks too often must not wear it.
MIN_WRITE_GAP_SECONDS = 600.0

#: How long the charger has to answer: counted from the first Get of the
#: check before a Set, and again from the Set for its echo and readback.
#: Nothing waits for it. Frames go on being read and published, and a
#: missing answer is settled on the first frame after this has passed.
WRITE_REPLY_SECONDS = 2.0

#: How long a Get may go unanswered before it is taken as lost. A reply
#: names only its register, so a reply for the battery type or the
#: absorption time can answer any Get for it still unanswered. The check
#: before a Set does not start while the settings round has one of those
#: Gets unanswered, so the answers the check takes are to its own Gets.
#: Only a reply later than this could be taken for the check's.
GET_LOST_SECONDS = 30.0

#: The oldest a request may be when its Set would go out. A request lives
#: no longer than the intent that wrote it, so one left behind by a
#: controller that stopped is skipped, not carried out later.
#:
#: The age is measured on the monotonic clock and never on the wall clock.
#: The wall clock here steps by hours or days when it first syncs after a
#: stale restore, and it can step back. Either step would change how old a
#: fresh request looks. The monotonic clock starts again at each boot,
#: so a request written in another boot has an age nobody can tell, and is
#: skipped. So is one stamped later than this boot's clock reads. The file's
#: own time is not used, even as a coarse guard. It is a wall clock time,
#: and any bound on it would skip a fresh request after a step.
MAX_REQUEST_AGE_SECONDS = 3600.0

#: Where the kernel says which boot this is: the file monitoring.control.files
#: reads to stamp a request.
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"

#: How often the request file is looked at, and the most of it that is read.
REQUEST_CHECK_SECONDS = 1.0
MAX_REQUEST_BYTES = 4096

#: The only keys a request may carry. A request that names anything else
#: asks for something this driver cannot do, and is refused.
REQUEST_KEYS = frozenset(("id", "absorption_time_hours", "boot_id",
                          "monotonic"))

#: The highest id that can be published exactly as a float, and the last id
#: that can be handled. Once it is handled, no request is taken until the
#: record is removed, which clears the id handled.
MAX_REQUEST_ID = 2 ** 53

#: The id published for a refused request that named no usable id.
NO_REQUEST_ID = -1

#: What cfg_write_result says about the request named by cfg_write_id.
WRITE_OK = 1.0          # sent, echoed and read back as asked
WRITE_FAILED = 0.0      # meant to be sent, and not confirmed
WRITE_REFUSED = -1.0    # the request breaks a rule
WRITE_SKIPPED = -2.0    # not user defined, not known, held already, or old
WRITE_WORDS = {WRITE_OK: "written", WRITE_FAILED: "failed",
               WRITE_REFUSED: "refused", WRITE_SKIPPED: "skipped"}

#: The fields the write channel publishes, once a request was handled.
WRITE_FIELDS = ("cfg_write_id", "cfg_write_result")

#: The least time between two writes of the record for refused and skipped
#: requests. Neither is bounded by the gap between Sets, so a controller
#: that writes a request every second would otherwise sync the card every
#: second. When the time has passed, the record is written with the outcome
#: that stands then, so the last outcome is kept and the ones between are
#: not. One not yet kept when the driver stops costs nothing unsafe: a
#: refusal uses up no id, and a skipped request was never sent, so it is
#: judged again under every rule. The record before a Set, and the outcome
#: of a Set, are kept at once.
RECORD_SPACING_SECONDS = 10.0
SPACED_RESULTS = (WRITE_REFUSED, WRITE_SKIPPED)

#: The register each step of a write in flight waits for an answer from,
#: and what that step is called in the log.
AWAITED = {"battery": BATTERY_TYPE, "absorption": ABSORPTION_TIME_LIMIT,
           "readback": ABSORPTION_TIME_LIMIT}
STEP_WORDS = {"battery": "the Get of the battery type",
              "absorption": "the Get of the absorption time",
              "echo": "the Set", "readback": "the readback"}

#: The most of a value quoted in the log. Quoted with repr, so nothing in a
#: request can start a line of its own.
QUOTE_LIMIT = 120


def _unanswered(step):
    """What a write in flight comes to when a step gets no good answer:
    failed once the Set went out, skipped before it."""
    return WRITE_FAILED if step in ("echo", "readback") else WRITE_SKIPPED


def _quote(value):
    text = repr(value)
    return text if len(text) <= QUOTE_LIMIT else text[:QUOTE_LIMIT] + "..."


def _say(text):
    """Write one line to the log.

    A log that cannot be written must not stop the stream, and must not
    change what a write is recorded as.
    """
    try:
        sys.stderr.write(text + "\n")
    except Exception:
        pass


def _finite(value):
    """A finite number as a float, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _request_id(value):
    """An id fit to handle and publish, or None."""
    if (isinstance(value, bool) or not isinstance(value, int)
            or not 0 <= value <= MAX_REQUEST_ID):
        return None
    return value


def boot_id():
    """This boot's identity, or None where the kernel does not say.

    Read from BOOT_ID_PATH each time, as monitoring.control.files reads it.
    None matches no request, so a driver that cannot tell the boot sends
    nothing.
    """
    try:
        with open(BOOT_ID_PATH) as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def monotonic():
    """Seconds on CLOCK_MONOTONIC, the clock monitoring.control.files
    stamps a request with. The clock is system wide within a boot, so the
    stamp and this reading compare."""
    return time.clock_gettime(time.CLOCK_MONOTONIC)


def parse_request(value):
    """Read a request: (id, hundredths of an hour, reason it is refused).

    None for something that is not a request at all, such as a torn file. A
    request without a usable id comes back with None for its id and the
    reason it is refused. A request with anything else wrong comes back
    with its id, no value and the reason. That includes a request with no
    boot id or no monotonic stamp. What the stamp says is judged when the
    Set would go out, by request_age.
    """
    if not isinstance(value, dict):
        return None
    request_id = _request_id(value.get("id"))
    if request_id is None:
        return None, None, ("the id %s is not a whole number from 0 to %d"
                            % (_quote(value.get("id")), MAX_REQUEST_ID))
    extra = set(value) - REQUEST_KEYS
    if extra:
        return request_id, None, (
            "the request names %s, and the absorption time is the only "
            "setting this driver writes" % _quote(sorted(map(str, extra))))
    hours = _finite(value.get("absorption_time_hours"))
    if hours is None:
        return request_id, None, "the absorption time %s is not a number" % (
            _quote(value.get("absorption_time_hours")))
    if not MIN_ABSORPTION_HOURS <= hours <= MAX_ABSORPTION_HOURS:
        return request_id, None, (
            "an absorption time of %r h is outside %g to %g h"
            % (hours, MIN_ABSORPTION_HOURS, MAX_ABSORPTION_HOURS))
    boot = value.get("boot_id")
    if not isinstance(boot, str) or not boot:
        return request_id, None, "the boot id %s is not a boot id" % (
            _quote(boot))
    if _finite(value.get("monotonic")) is None:
        return request_id, None, "the monotonic stamp %s is not a number" % (
            _quote(value.get("monotonic")))
    return request_id, int(round(hours * 100)), None


def request_age(value, this_boot, now):
    """How long ago a request that parse_request takes was written, in
    seconds of this boot's monotonic clock `now`. None when that cannot be
    told: the request was written in another boot, or this boot is not
    known."""
    if this_boot is None or value.get("boot_id") != this_boot:
        return None
    return now - float(value["monotonic"])


def _read_regular(path, limit):
    """The text of a regular file of at most `limit` bytes.

    Opened without blocking, so a pipe planted at the path cannot hang the
    stream. Raises OSError, FileNotFoundError among them, and ValueError for
    something that is not a regular file, is too big or is not text. The
    descriptor is closed on every path. It is checked before it is wrapped,
    since wrapping one that names a directory fails and leaves it open.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("%s is not a regular file" % path)
        handle = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("%s is over %d bytes" % (path, limit))
    return data.decode("utf-8")


def _load_request(path):
    """The parsed request file, or None if it is missing, torn or too big."""
    try:
        return json.loads(_read_regular(path, MAX_REQUEST_BYTES))
    except (OSError, ValueError, RecursionError):
        return None


class RecordDamaged(ValueError):
    """A record of the requests handled that cannot be read."""


def read_record(path):
    """What the record holds: (the id last handled, (id, result) of the last
    outcome). (None, None) when there is no record.

    Raises RecordDamaged when a record is there and cannot be read, since it
    then cannot say which id was handled. A record without its "handled"
    key is damaged too. Read as no id handled, it would have the request it
    names judged again, and a failed write would then be sent a second time.
    """
    try:
        value = json.loads(_read_regular(path, MAX_REQUEST_BYTES))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as exc:
        raise RecordDamaged(str(exc))
    if not isinstance(value, dict):
        raise RecordDamaged("the record is not an object")
    if "handled" not in value:
        raise RecordDamaged("the record does not say which id was handled")
    handled = value.get("handled")
    shown = value.get("id")
    result = _finite(value.get("result"))
    if handled is not None and _request_id(handled) is None:
        raise RecordDamaged("the record's handled id is not an id")
    if _request_id(shown) is None and not (
            isinstance(shown, int) and not isinstance(shown, bool)
            and shown == NO_REQUEST_ID):
        raise RecordDamaged("the record's id is not an id")
    if result is None or result not in WRITE_WORDS:
        raise RecordDamaged("the record's result is not a result")
    return handled, (shown, result)


def write_record(path, handled, request_id, result):
    """Keep the id last handled and the last outcome, by temp and rename.

    Synced, the directory too, so the id handled survives a power cut. The
    temp file is made fresh and the open refuses to follow a link, so a link
    planted at its name cannot send the write somewhere else.
    """
    directory = os.path.dirname(path) or "."
    temporary = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump({"handled": handled, "id": request_id,
                       "result": result}, handle)
            os.fchmod(handle.fileno(), 0o644)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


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
        # One path, or several, tried in order. A cable of another make
        # shows up under another name, so a node that is switched between
        # two cables lists both and uses the first that is plugged in.
        ports = required(self.params, "port", name)
        if isinstance(ports, str):
            ports = [ports]
        if (not isinstance(ports, list) or not ports
                or not all(isinstance(p, str) and p for p in ports)):
            raise DriverError("device %s: port must be a path or a list of "
                              "paths, found %r" % (name, ports))
        self.ports = ports
        self.port = ports[0]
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
        # When each Get still unanswered was sent, by register, oldest
        # first.
        self._unanswered_gets = {}
        # Where the load controller leaves a request to change the absorption
        # time, and where this driver keeps the id it last handled. Both
        # absent means no Set is ever sent.
        self.request_file = self.params.get("request_file")
        self.record_file = self.params.get("record_file")
        if bool(self.request_file) != bool(self.record_file):
            raise DriverError(
                "device %r needs request_file and record_file together, or "
                "neither" % name)
        self._handled_id = None
        self._outcome = None
        self._pending = None
        self._in_flight = None
        self._request_seen = None
        self._unread_seen = None
        self._next_look = 0.0
        self._write_after = None
        self._record_lags = False
        self._spaced_at = None
        self._record_damaged = False

    def _ask(self, register, now):
        """Send a Get, and count it unanswered until a reply for its
        register comes or it is taken as lost."""
        self._unanswered_gets[register] = (
            self._live_gets(register, now) + [now])
        self._serial.write(hex_get(register))

    def _live_gets(self, register, now):
        """When the Gets for a register still unanswered and not taken as
        lost were sent, oldest first."""
        live = [at for at in self._unanswered_gets.get(register, ())
                if now - at < GET_LOST_SECONDS]
        self._unanswered_gets[register] = live
        return live

    def _heard(self, line):
        """Keep the value from one HEX reply to a Get, if it is a setting,
        and give a write in flight the answer it waits for."""
        try:
            command, payload = hex_parse(line)
        except HexError:
            return
        if command == SET:
            self._heard_set(payload)
            return
        try:
            register, flags, value = hex_get_reply(command, payload)
        except HexError:
            return
        waiting = self._unanswered_gets.get(register)
        if waiting:
            waiting.pop(0)
        if not flags:
            for field, reg, size, divisor, signed in SETTINGS:
                if reg == register and len(value) == size:
                    number = int.from_bytes(value, "little", signed=signed)
                    self._settings[field] = (number / divisor,
                                             time.monotonic())
        flight = self._in_flight
        if flight is not None and register == AWAITED.get(flight["step"]):
            self._heard_awaited(flight, flags, value)

    def _heard_awaited(self, flight, flags, value):
        """Take the answer to a Get that a write in flight waits for."""
        step = flight["step"]
        size = 1 if step == "battery" else 2
        if flags or len(value) != size:
            self._finish(_unanswered(step), "%s was answered with %s" % (
                STEP_WORDS[step], "flags %#04x" % flags if flags
                else "%d bytes" % len(value)))
            return
        number = hex_unsigned(value)
        if step == "battery":
            flight["battery"] = number
            flight["step"] = "absorption"
            self._flight_ask(ABSORPTION_TIME_LIMIT)
        elif step == "absorption":
            self._judge(flight, number)
        elif number == flight["hundredths"]:
            self._finish(WRITE_OK, "read back as %.2f h" % (number / 100.0))
        else:
            self._finish(WRITE_FAILED, "read back as %.2f h, not %.2f h" % (
                number / 100.0, flight["hundredths"] / 100.0))

    def _heard_set(self, payload):
        """Take the echo of the Set in flight, and ask for the readback."""
        flight = self._in_flight
        if flight is None or flight["step"] != "echo":
            return
        try:
            register, flags, value = hex_set_reply(SET, payload)
        except HexError:
            return
        if register != ABSORPTION_TIME_LIMIT:
            return
        if flags:
            self._finish(WRITE_FAILED, "the echo carried flags %#04x" % flags)
            return
        if len(value) != 2 or hex_unsigned(value) != flight["hundredths"]:
            self._finish(WRITE_FAILED, "the echo carried another value")
            return
        flight["step"] = "readback"
        self._flight_ask(ABSORPTION_TIME_LIMIT)

    # -- the write channel --------------------------------------------------

    def _open_write_channel(self, now):
        """Start the write channel as the stream starts: no Set for the
        whole gap, and the id last handled from the record."""
        self._write_after = now + MIN_WRITE_GAP_SECONDS
        try:
            self._handled_id, self._outcome = read_record(self.record_file)
        except RecordDamaged as exc:
            # A damaged record cannot say which id was handled. The first
            # request read with a usable id, there at the start or later, is
            # taken as handled and skipped, never sent: it may be the one
            # the record named. A higher id is handled as usual.
            self._handled_id = None
            self._outcome = None
            self._record_damaged = True
            _say("absorption time record %s cannot be read, so the first "
                 "request read is not acted on: %s"
                 % (self.record_file, _quote(str(exc))))

    def _write_fields(self):
        if self._outcome is None:
            return {}
        shown, result = self._outcome
        return {"cfg_write_id": float(shown), "cfg_write_result": result}

    def _serve_write(self, now):
        """Take the write channel one step, on a good frame.

        Returns whether a write is in flight. No Get from the settings round
        goes out meanwhile, so the answers that settle the write are the
        ones it asked for.
        """
        if not self.request_file:
            return False
        flight = self._in_flight
        if flight is not None:
            if now - flight["since"] <= WRITE_REPLY_SECONDS:
                return True
            self._finish(_unanswered(flight["step"]),
                         "no answer to %s" % STEP_WORDS[flight["step"]])
        # Never while a write is in flight: the record then holds the id of
        # the Set, and the state here does not yet.
        if (self._record_lags
                and now - self._spaced_at >= RECORD_SPACING_SECONDS):
            self._keep_record(now)
        if now >= self._next_look:
            self._next_look = now + REQUEST_CHECK_SECONDS
            self._look()
        if self._pending is not None and now >= self._write_after:
            if any(self._live_gets(register, now)
                   for register in (BATTERY_TYPE, ABSORPTION_TIME_LIMIT)):
                # A Get sent before may still be answered, and its answer
                # would be taken for the check's. The round waits too.
                return True
            self._begin(now)
        return self._in_flight is not None

    def _look(self):
        """Read the request file, if it changed since it was last read.

        A missing file withdraws a request still waiting. One that cannot be
        read, or does not hold a request, is read again at every look, since
        a read can fail for a moment. It is reported once for each version
        of the file.
        """
        try:
            info = os.stat(self.request_file)
        except FileNotFoundError:
            self._request_seen = None
            self._pending = None
            return
        except OSError:
            return
        seen = (info.st_ino, info.st_mtime_ns, info.st_size)
        if seen == self._request_seen:
            return
        self._request_seen = seen
        self._pending = None
        content = _load_request(self.request_file)
        parsed = parse_request(content)
        if parsed is None:
            self._request_seen = None
            if seen != self._unread_seen:
                self._unread_seen = seen
                _say("absorption time request file %s cannot be read or does "
                     "not hold a request, so it is ignored"
                     % self.request_file)
            return
        request_id, hundredths, refusal = parsed
        if (request_id is not None and self._handled_id is not None
                and request_id <= self._handled_id):
            _say("absorption time request %d is ignored: the last id handled "
                 "is %d, and only a higher id is taken: %s"
                 % (request_id, self._handled_id, _quote(content)))
            return
        if self._record_damaged and request_id is not None:
            self._record_damaged = False
            self._conclude(request_id, WRITE_SKIPPED, (
                "the record was damaged, so this request may have been sent "
                "already"))
            return
        if refusal is not None:
            # A refusal does not use up the id, so a corrected request can
            # carry it, and a request with a wild id cannot lock the channel.
            self._conclude(request_id, WRITE_REFUSED, refusal, consume=False)
            return
        self._pending = (request_id, hundredths)

    def _begin(self, now):
        """Start the check before a Set: the battery type and then the
        absorption time, both asked for afresh, since a setting read before
        the request fell due may no longer hold."""
        request_id, hundredths = self._pending
        self._pending = None
        problem = self._request_problem(request_id, hundredths)
        if problem is not None:
            result, why = problem
            if result is None:
                self._withdrawn(request_id, why)
            else:
                self._conclude(request_id, result, why)
            return
        self._in_flight = {"id": request_id, "hundredths": hundredths,
                           "step": "battery", "since": now, "battery": None}
        self._flight_ask(BATTERY_TYPE)

    def _request_problem(self, request_id, hundredths):
        """Why the request may not go ahead as the file stands, as (result,
        reason), or None. A result of None means the request was withdrawn:
        the file is gone or holds another request, which the next look
        takes up."""
        content = _load_request(self.request_file)
        if content is None:
            return None, "the request file is gone or cannot be read"
        parsed = parse_request(content)
        if parsed is None or parsed[:2] != (request_id, hundredths):
            return None, "the request file holds another request"
        this_boot = boot_id()
        if this_boot is None:
            return WRITE_SKIPPED, ("boot not known: the kernel does not say "
                                   "which boot this is, so the request's age "
                                   "cannot be told")
        age = request_age(content, this_boot, monotonic())
        if age is None:
            return WRITE_SKIPPED, ("the request was written in another boot, "
                                   "so its age cannot be told")
        if age < 0:
            return WRITE_SKIPPED, (
                "the request is stamped %.0f s later than this boot's clock "
                "reads, so its age cannot be told" % -age)
        if age > MAX_REQUEST_AGE_SECONDS:
            return WRITE_SKIPPED, (
                "the request is %.0f s old, and a request is carried out only "
                "within %.0f s of being written"
                % (age, MAX_REQUEST_AGE_SECONDS))
        return None

    def _withdrawn(self, request_id, why):
        """Drop a request the file no longer holds as it was. The file is
        read again at the next look, since the read that found it gone may
        have failed for a moment."""
        self._request_seen = None
        _say("absorption time request %d withdrawn: %s" % (request_id, why))

    def _flight_ask(self, register):
        """Ask for a register a write in flight waits for. A Get that cannot
        be sent settles the write."""
        try:
            self._ask(register, time.monotonic())
        except Exception as exc:
            step = self._in_flight["step"]
            self._finish(_unanswered(step), "%s could not be sent: %s"
                         % (STEP_WORDS[step], _quote(str(exc))))

    def _judge(self, flight, current):
        """Skip the request or send its Set, on the answers just read."""
        request_id, hundredths = flight["id"], flight["hundredths"]
        if flight["battery"] != USER_DEFINED_BATTERY:
            self._finish(WRITE_SKIPPED, "the battery type is %d, not user "
                         "defined" % flight["battery"])
            return
        if abs(current - hundredths) < MIN_ABSORPTION_CHANGE:
            self._finish(WRITE_SKIPPED, "the charger holds %.2f h already"
                         % (current / 100.0))
            return
        problem = self._request_problem(request_id, hundredths)
        if problem is not None:
            result, why = problem
            if result is None:
                self._in_flight = None
                self._withdrawn(request_id, why)
            else:
                self._finish(result, why)
            return
        self._send(flight)

    def _send(self, flight):
        frame = hex_set_absorption_time(flight["hundredths"])
        # Kept before the Set goes out, so a driver that stops before the
        # outcome is known holds the id as handled and never sends it again.
        try:
            write_record(self.record_file, flight["id"], flight["id"],
                         WRITE_FAILED)
        except OSError as exc:
            self._finish(WRITE_FAILED, "nothing was sent, because the record "
                         "cannot be kept: %s" % _quote(str(exc)), keep=False)
            return
        # Read after the record is kept, which can take a while on a card,
        # so the echo has the whole of WRITE_REPLY_SECONDS from the Set. The
        # gap is counted from the attempt: a write that raises may still
        # have put bytes on the line.
        now = time.monotonic()
        self._write_after = now + MIN_WRITE_GAP_SECONDS
        flight["step"] = "echo"
        flight["since"] = now
        try:
            self._serial.write(frame)
        except Exception as exc:
            self._finish(WRITE_FAILED, "the Set could not be sent: %s"
                         % _quote(str(exc)))

    def _finish(self, result, why, keep=True):
        """Settle the write in flight. After a Set, every setting is read
        again soon, so what the charger holds is published whatever
        happened."""
        flight, self._in_flight = self._in_flight, None
        if flight["step"] in ("echo", "readback"):
            self._to_ask = []
            self._next_round = 0.0
        self._conclude(flight["id"], result, why, keep=keep)

    def _conclude(self, request_id, result, why, keep=True, consume=True):
        """Record an outcome, then log it. The record comes first, so a log
        that cannot be written changes nothing about it. A refused or
        skipped outcome soon after another is kept once
        RECORD_SPACING_SECONDS has passed."""
        self._pending = None
        if consume:
            self._handled_id = request_id
        shown = NO_REQUEST_ID if request_id is None else request_id
        self._outcome = (shown, result)
        # A damaged record stays as it is until a request with a usable id
        # settles it. Written over sooner, with no id handled, it would read
        # as sound after a restart.
        if keep and not self._record_damaged:
            now = time.monotonic()
            if (result in SPACED_RESULTS and self._spaced_at is not None
                    and now - self._spaced_at < RECORD_SPACING_SECONDS):
                self._record_lags = True
            else:
                self._keep_record(now)
        _say("absorption time request %d %s: %s"
             % (shown, WRITE_WORDS[result], why))

    def _keep_record(self, now):
        """Write the record of the id handled and the outcome, as they
        stand."""
        shown, result = self._outcome
        self._record_lags = False
        if result in SPACED_RESULTS:
            self._spaced_at = now
        try:
            write_record(self.record_file, self._handled_id, shown, result)
        except OSError as exc:
            _say("absorption time record %s cannot be kept: %s"
                 % (self.record_file, _quote(str(exc))))

    def _ask_next(self, now):
        """Send one Get, a second apart, until every setting was asked for."""
        if not self.settings_every:
            return
        if not self._to_ask and now >= self._next_round:
            self._to_ask = [reg for _, reg, _, _, _ in SETTINGS]
            self._next_round = now + self.settings_every
        if self._to_ask:
            try:
                self._ask(self._to_ask.pop(0), now)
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
        present = [p for p in self.ports if os.path.exists(p)]
        if present:
            self.port = present[0]
        elif len(self.ports) > 1:
            raise DriverError("cannot open any of %s: none is there"
                              % ", ".join(self.ports))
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

        With a request file, each good frame also takes the write channel
        one step. A write goes out on the port already open, between frames,
        and its echo and readback are taken as they arrive, so the stream is
        never held up waiting for them.
        """
        emit_every = _seconds(self.params.get("emit_every", 30))
        if self.request_file:
            self._open_write_channel(time.monotonic())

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
            if not self._serve_write(now):
                self._ask_next(now)
            if last_emit is not None and now - last_emit < emit_every:
                continue
            last_emit = now
            reading = normalize(raw)
            reading.update(self._settings_now(now))
            reading.update(self._write_fields())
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

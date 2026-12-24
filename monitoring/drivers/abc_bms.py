"""ABC-BMS battery packs over Bluetooth low energy.

SOK and others. The protocol belongs to the BMS maker rather than to the
battery brand, so this is named after the protocol: one brand can ship two
unrelated protocols across its range, and one protocol appears under many
brands.

The protocol was reverse engineered from the ABC-BMS Android application by
others, and this is an independent implementation of what they documented
rather than a copy of their code. Two published implementations informed it:
batmon-ha (MIT) and aiobmsble (Apache-2.0). The second is the more complete,
and the resolution of the cell-voltage paging below is its contribution.

How it works
------------
A serial-over-Bluetooth arrangement: service ``ffe0``, write commands to
``ffe2``, receive notifications on ``ffe1``.

A command is six bytes: ``EE <command> 00 00 00`` followed by a CRC-8. The
replies are fixed twenty-byte frames beginning ``CC``, with a message
identifier in the second byte and a CRC-8 in the last.

    C0  identity        replies F1
    C1  status          replies F0, F2
    C2  detail          replies F0, F3, F4
    C4  protection      replies F9

Cell voltages arrive as several ``F4`` frames carrying a few cells each,
which the reader concatenates. The number of cells is then taken from the
length of what accumulated rather than assumed, which is what makes one
implementation work for a four-cell 12 V pack and a sixteen-cell 48 V rack
pack alike.

What is certain and what is not
-------------------------------
The transport, the framing, the checksum and the command set are certain:
they are consistent across both published implementations and a frame that
disagrees is rejected by its own checksum.

The field offsets are less certain. The two references disagree about where
some values sit, because they index from different places, and both were
written against small 12 V packs. So the decoding here is table-driven, to
make a correction a one-line change, and every value is range-checked before
it is published. A wrong offset then produces a loud failure rather than a
plausible-looking number in the database, which is the failure this project
cares about most.

Use ``--raw`` against a real pack to see the frames before trusting a field.
"""

import struct
import sys

from ..duration import seconds as _seconds
from .base import Driver, DriverError, connected, required, run_abandonable

SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000ffe2-0000-1000-8000-00805f9b34fb"

COMMAND_HEAD = 0xEE
RESPONSE_HEAD = 0xCC
FRAME_LENGTH = 0x14          # every reply is exactly twenty bytes

#: Commands worth sending for a reading, and the messages each should bring.
READ_COMMANDS = ((0xC1, (0xF0, 0xF2)), (0xC2, (0xF0, 0xF3, 0xF4)), (0xC4, (0xF9,)))
IDENTITY_COMMAND = (0xC0, (0xF1,))

#: The message carrying protection and alarm status, requested by 0xC4.
ALARM_MESSAGE = 0xF9

#: The sixteen protection states the pack reports, in the order the message
#: carries them: one byte each, starting at offset 2, where 0x01 means the
#: state is active and 0x00 means it is not. A bit field would be the obvious
#: guess and is wrong; the pack spends a whole byte on each.
#:
#: The short names are the ones the vendor application prints on its
#: protection screen, kept here so somebody holding a phone next to the rack
#: can match what it shows against what this publishes. The descriptions are
#: what they stand for.
PROTECTION_STATES = (
    ("COV", "a cell above its charge voltage limit"),
    ("FC", "fully charged"),
    ("SOCC", "state of charge high, charging"),
    ("OTC", "pack too warm to charge"),
    ("UTC", "pack too cold to charge"),
    ("BOTC", "board too warm, charging"),
    ("CUV", "a cell below its discharge voltage limit"),
    ("FD", "fully discharged"),
    ("SOCD", "state of charge low, discharging"),
    ("OTD", "pack too warm to discharge"),
    ("UTD", "pack too cold to discharge"),
    ("BOTD", "board too warm, discharging"),
    ("SCD", "short circuit on discharge"),
    ("OCD", "over current on discharge"),
    ("UVP", "pack under voltage"),
    ("OVP", "pack over voltage"),
)

#: Where the first protection byte sits, after the frame head and the message
#: identifier.
PROTECTION_OFFSET = 2

#: What an active state reads as. Anything else counts as inactive rather
#: than as a fault, so a pack that puts something unexpected in one of these
#: bytes does not invent an alarm nobody can act on.
PROTECTION_ACTIVE = 0x01

#: The message carrying cell voltages, which arrives in several parts.
CELL_MESSAGE = 0xF4

#: Fewer cells than this is a coincidence rather than a pack. One byte pair
#: that happens to fall inside the plausible range would otherwise decode as
#: a one cell battery.
MIN_CELLS = 2

#: Key under which the transport records commands that brought no reply. Not
#: a message identifier: no pack sends this.
UNANSWERED = "unanswered"


class Field:
    """One value inside a reply frame.

    Declared rather than coded so that correcting an offset against real
    hardware is a one-line change instead of surgery on a parser.
    """

    def __init__(self, name, message, offset, length, signed=False,
                 scale=1.0, shift=0.0, low=None, high=None, little_endian=True):
        self.name = name
        self.message = message
        self.offset = offset
        self.length = length
        self.signed = signed
        self.scale = scale
        self.shift = shift
        self.low = low
        self.high = high
        self.little_endian = little_endian

    def read(self, frame):
        raw = frame[self.offset:self.offset + self.length]
        if len(raw) != self.length:
            return None
        if not self.little_endian:
            raw = bytes(reversed(raw))
        value = int.from_bytes(raw, "little", signed=self.signed)
        # Always a float. InfluxDB refuses a field whose type changes between
        # writes, so a field declared with a whole-number scale must not
        # publish an integer the first time it happens to read one.
        return float(value * self.scale + self.shift)

    def plausible(self, value):
        if value is None:
            return False
        if self.low is not None and value < self.low:
            return False
        if self.high is not None and value > self.high:
            return False
        return True


#: Bounds are deliberately wide: they exist to catch an offset that is wrong
#: by a byte, not to judge the health of a battery.
FIELDS = (
    Field("pack_volts", 0xF0, 2, 3, scale=0.001, low=4.0, high=120.0),
    Field("pack_amps", 0xF0, 5, 3, signed=True, scale=0.001,
          low=-600.0, high=600.0),
    Field("design_capacity_ah", 0xF0, 8, 3, scale=0.001, low=1.0, high=2000.0),
    Field("remaining_capacity_ah", 0xF0, 11, 3, scale=0.001, low=0.0, high=2000.0),
    Field("cycles", 0xF0, 14, 2, low=0.0, high=65000.0),
    Field("state_of_charge_pct", 0xF0, 16, 1, low=0.0, high=100.0),
    Field("charge_mosfet_on", 0xF2, 2, 1, low=0.0, high=1.0),
    Field("discharge_mosfet_on", 0xF2, 3, 1, low=0.0, high=1.0),
    Field("temperature_sensors", 0xF2, 4, 1, low=0.0, high=16.0),
    # Temperatures sit immediately after the sensor count, as two byte signed
    # little-endian degrees Celsius. Confirmed against a pack whose
    # application showed 25 C and 24 C while the frame carried 19 00 18 00.
    # Read by temperatures() rather than declared here, because the count says
    # how many there are and a pack with three would otherwise lose one.
    Field("heater_on", 0xF3, 8, 1, low=0.0, high=1.0),
)


def crc8(data):
    """The Dallas and Maxim CRC-8, which this protocol uses throughout."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8C if crc & 1 else crc >> 1
    return crc


def command(code):
    """Build one command: the five byte request and its checksum."""
    frame = bytes([COMMAND_HEAD, code, 0x00, 0x00, 0x00])
    return frame + bytes([crc8(frame)])


def frame_is_valid(frame):
    """Whether a reply is well formed. Returns a reason, or None if it is."""
    if len(frame) != FRAME_LENGTH:
        return "expected %d bytes, got %d" % (FRAME_LENGTH, len(frame))
    if frame[0] != RESPONSE_HEAD:
        return "starts with %#04x, not %#04x" % (frame[0], RESPONSE_HEAD)
    if crc8(frame[:-1]) != frame[-1]:
        return "checksum does not match"
    return None


def unanswered_commands(wanted, sent, replies):
    """The commands that no frame of their own answered.

    `sent` holds, for each command in `wanted`, how many frames had arrived
    when it was written, and `replies` the identifier of every frame in the
    order it came. A frame is credited to the earliest command sent before it
    that asks for its identifier and has not had one yet. So a reply that
    comes after the settle gap goes to the command it answers, never to the
    one that happened to be waiting, and a message two commands both return,
    such as the status message, goes to each of them in turn. A message that
    two commands return does not on its own show either was answered.
    """
    got = [set() for _ in wanted]
    for index, identifier in enumerate(replies):
        for number, ((_, ids), start) in enumerate(zip(wanted, sent)):
            if (start <= index and identifier in ids
                    and identifier not in got[number]):
                got[number].add(identifier)
                break
    # A message two commands return proves neither of them was heard, since
    # either could have been the one that was silent. A command is answered
    # when every message that only it returns has come, or, with none of its
    # own, when any of its messages has.
    unanswered = []
    for number, (code, ids) in enumerate(wanted):
        others = set()
        for other, (_, other_ids) in enumerate(wanted):
            if other != number:
                others.update(other_ids)
        own = set(ids) - others
        if (own and not own <= got[number]) or not got[number]:
            unanswered.append(code)
    return unanswered


def collect(messages, frame):
    """Add one validated frame to the messages gathered so far.

    Cell voltages arrive as several frames carrying a few cells each. They are
    joined rather than replaced, which is what lets one reader handle a
    four-cell pack and a sixteen-cell one without being told which it has.
    """
    identifier = frame[1]
    if identifier == CELL_MESSAGE and CELL_MESSAGE in messages:
        messages[identifier] = messages[identifier][:-2] + frame[2:]
    else:
        messages[identifier] = bytes(frame)
    return identifier


#: Bytes per cell entry, and where the parts sit inside one.
#:
#: Measured against a pack rather than assumed. One frame reads:
#:
#:     cc f4 | 01 e8 0c 00 | 02 dc 0c 00 | ... | 00 crc
#:             cell 1        cell 2
#:             3304 mV       3292 mV
#:
#: so an entry is a one byte index, a two byte little-endian millivolt
#: reading, and one byte of padding.
CELL_ENTRY = 4
CELL_INDEX_BYTES = 1
CELL_VALUE_BYTES = 2


def cell_voltages(message, entry_size=CELL_ENTRY):
    """Cell voltages from the accumulated cell message.

    The count comes from how much arrived, never from an assumption about the
    pack: the same reader must handle a four-cell 12 V pack and a sixteen-cell
    48 V rack pack.

    The entry layout is measured against a pack, and the scan still
    validates itself rather than trusting a stride, because a published
    layout for this protocol disagrees with what the hardware sends. Each
    entry is read as a cell index and a voltage, and the result is accepted
    only if the indices come out distinct, within range, and starting at
    one. Anything else returns nothing, because no cell data is better than
    cell data silently shifted by a byte.

    Use ``--raw`` against a pack and compare before relying on these.
    """
    if not message or len(message) < entry_size + 2:
        return []

    body = message[2:]
    found = {}
    for start in range(0, len(body) - entry_size + 1, entry_size):
        index = int.from_bytes(
            body[start:start + CELL_INDEX_BYTES], "little")
        millivolts = int.from_bytes(
            body[start + CELL_INDEX_BYTES:
                 start + CELL_INDEX_BYTES + CELL_VALUE_BYTES], "little")
        if 0 <= index <= 64 and 1000 <= millivolts <= 5000:
            found.setdefault(index, millivolts)

    if len(found) < MIN_CELLS:
        return []

    # Self-check: a pack numbers its cells consecutively with no gaps. The
    # references disagree about whether the first cell is zero or one, so both
    # are accepted and nothing else is.
    #
    # Reading a zero-based pack as one-based is not a harmless off-by-one. It
    # drops the first cell, and the remaining indices still form a complete
    # run, so the count, the minimum and the spread all come out plausible and
    # wrong. That is the one outcome this reader exists to prevent.
    if set(found) not in (set(range(1, len(found) + 1)),
                          set(range(0, len(found)))):
        return []

    return [found[index] for index in sorted(found)]


#: Where the temperature readings start inside message F2, and their size.
TEMP_OFFSET = 5
TEMP_BYTES = 2

#: What a battery temperature can plausibly be, in Celsius. Wide on purpose:
#: this catches an offset that moved, not a battery in trouble.
TEMP_MIN_C, TEMP_MAX_C = -40.0, 90.0


def protection(message):
    """The pack's protection states, as a bit field and as a list of names.

    Returns nothing at all when the message is absent or too short, rather
    than zeroes: no reply is not the same as a healthy reply, and publishing
    a calm zero for a pack that said nothing is the one answer that could
    hide a fault.
    """
    needed = PROTECTION_OFFSET + len(PROTECTION_STATES)
    if not message or len(message) < needed:
        return {}

    flags, active = 0, []
    for index, (name, _description) in enumerate(PROTECTION_STATES):
        if message[PROTECTION_OFFSET + index] == PROTECTION_ACTIVE:
            flags |= 1 << index
            active.append(name)
    return {"alarm_flags": float(flags), "alarm_active": ",".join(active)}


def temperatures(message):
    """Celsius readings from the status message, by sensor number from 1.

    The count comes from the frame rather than from an assumption, so a pack
    with three sensors reports three. A reading outside a plausible range is
    dropped rather than published, on the same principle as everything else
    here: a wrong number is worse than a missing one. The others keep their
    own numbers, so temp_2 is always the second sensor whichever one failed.
    """
    if not message or len(message) <= TEMP_OFFSET:
        return []

    count = message[4]
    if not 1 <= count <= 8:
        return []

    out = []
    for index in range(count):
        start = TEMP_OFFSET + index * TEMP_BYTES
        raw = message[start:start + TEMP_BYTES]
        if len(raw) != TEMP_BYTES:
            break
        celsius = int.from_bytes(raw, "little", signed=True)
        if TEMP_MIN_C <= celsius <= TEMP_MAX_C:
            out.append((index + 1, float(celsius)))
    return out


def parse(messages):
    """Turn gathered messages into published values.

    A value outside its plausible range is dropped rather than published,
    because the commonest cause is an offset that is wrong by a byte, and a
    wrong number in the database is worse than a missing one.
    """
    out = {}
    rejected = []

    unanswered = messages.get(UNANSWERED) or []

    for field in FIELDS:
        frame = messages.get(field.message)
        if not frame:
            continue
        value = field.read(frame)
        if field.plausible(value):
            out[field.name] = value
        elif value is not None:
            rejected.append("%s=%g" % (field.name, value))

    for number, celsius in temperatures(messages.get(0xF2)):
        out["temp_%d" % number] = round(celsius * 9.0 / 5.0 + 32.0, 1)

    # The pack's own protection states, as a number to alert on and a list
    # to read.
    #
    # `alarm_flags` is zero when the pack is content, which is the whole
    # alerting rule, and each state owns one bit so a value can be taken
    # apart against PROTECTION_STATES. `alarm_active` names what is set,
    # because a number alone sends somebody to the source at the moment they
    # are least able to read it.
    out.update(protection(messages.get(ALARM_MESSAGE)))

    cells = cell_voltages(messages.get(CELL_MESSAGE))
    if cells:
        out["cell_count"] = float(len(cells))
        out["cell_min_volts"] = round(min(cells) / 1000.0, 3)
        out["cell_max_volts"] = round(max(cells) / 1000.0, 3)
        out["cell_spread_volts"] = round((max(cells) - min(cells)) / 1000.0, 3)
        # Each cell by itself. The summary says the pack is fine; only the
        # individual series shows one cell walking away from the others over
        # weeks. That drift is what kills a pack at this site, and the
        # summary fields give no warning of it at all.
        for number, millivolts in enumerate(cells, start=1):
            out["cell_%02d_volts" % number] = round(millivolts / 1000.0, 3)

    # Voltage is the anchor for trusting the rest. Current cannot be
    # range-checked usefully, because a resting pack really does read near
    # zero, so a frame of noise leaves a plausible-looking current behind and
    # the reading would claim success on the strength of it. A pack that
    # answers at all has a voltage inside its own chemistry's range.
    if "pack_volts" not in out:
        raise DriverError(
            "no plausible pack voltage, so nothing read is trusted%s" % (
                "; out of range: " + ", ".join(rejected) if rejected else ""))

    if not out:
        raise DriverError(
            "no usable values%s" % (
                "; out of range: " + ", ".join(rejected) if rejected else ""))
    if rejected:
        out["rejected_fields"] = ", ".join(rejected)
    out["commands_unanswered"] = float(len(unanswered))
    return out


class AbcBmsDriver(Driver):
    """A pack whose BMS speaks ABC-BMS, read over Bluetooth."""

    description = "ABC-BMS battery pack over Bluetooth (SOK and others)"
    needs_bluetooth = True
    # A cold Bluetooth connect alone takes 10 to 40 seconds, and each reading
    # sends three commands and waits for quiet after each.
    slow_read = True
    # Connect, read and disconnect each time rather than holding the link:
    # these modules accept one connection at a time, so a held connection
    # locks the vendor's phone application out of the battery.
    modes = ("poll",)

    def __init__(self, name, params, tags):
        Driver.__init__(self, name, params, tags)
        self.address = required(self.params, "address", name)
        # Durations, not bare numbers. Node files write 40s everywhere else
        # and a driver that demands a float turns a consistent file into a
        # device that cannot be built.
        self.timeout = _seconds(self.params.get("timeout", 40),
                                "device %r timeout" % name)
        self.settle = _seconds(self.params.get("settle", 2.0),
                               "device %r settle" % name)
        # Injected by the tests. Production builds one from bleak on demand,
        # so importing this module needs no Bluetooth stack.
        self.transport = self.params.get("transport")

    def _exchange(self, wanted):
        transport = self.transport or _BleakTransport(
            self.address, self.timeout, self.settle)
        try:
            return transport.exchange(wanted)
        finally:
            if transport is not self.transport:
                transport.close()

    def read(self):
        return parse(self._exchange(READ_COMMANDS))

    def check(self):
        messages = self._exchange((IDENTITY_COMMAND,))
        identity = messages.get(0xF1)
        if not identity:
            raise DriverError(
                "%s did not identify itself. It may be out of range, or "
                "another device may be holding the one connection it allows"
                % self.address)
        name = bytes(identity[2:-1]).decode("ascii", "replace").strip("\x00 ")
        return "pack %s answering%s" % (self.address, (", %s" % name) if name else "")

    def raw(self):
        """Every frame the pack returns, for confirming a field offset.

        The gathered messages are keyed by frame identifier, except for the
        record of commands that brought no reply, which is keyed by name. Only
        the frames can be sorted and formatted as numbers, and a pack that
        answers some commands and not others is the case this mode exists for,
        so the two are separated rather than assumed to be alike.
        """
        messages = self._exchange(READ_COMMANDS + (IDENTITY_COMMAND,))

        out = {("%#04x" % key): bytes(value).hex(" ")
               for key, value in sorted(
                   (k, v) for k, v in messages.items() if isinstance(k, int))}

        unanswered = messages.get(UNANSWERED)
        if unanswered:
            out["unanswered_commands"] = ", ".join("%#04x" % c for c in unanswered)
        return out


class _BleakTransport:
    """Talks to the pack, and knows nothing about what the bytes mean.

    Separated so the protocol above is testable with no Bluetooth stack
    installed, which is most of the value: the parsing is where the mistakes
    are, and the radio is where the slowness is.
    """

    def __init__(self, address, timeout, settle,
                 client_factory=None):
        self.address = address
        self.timeout = timeout
        self.settle = settle
        # Injected by the tests, so the exchange is exercised as
        # written rather than replaced. Production builds a bleak
        # client, so importing this module needs no radio stack.
        self.client_factory = client_factory

    def exchange(self, wanted):
        """Run the exchange on a thread this call is willing to abandon.

        Only the connect was ever bounded. Enabling notifications, each
        write, disabling them again and the disconnect are all unbounded
        calls on the system bus, and the install script runs a device check
        with telegraf stopped, so one that hangs there takes the whole node
        down until somebody notices.
        """
        import asyncio
        return run_abandonable(
            self.address, self.timeout,
            lambda: asyncio.run(self._guarded(wanted)))

    async def _guarded(self, wanted):
        """One deadline over the whole exchange, not just the connect."""
        import asyncio
        try:
            return await asyncio.wait_for(self._exchange(wanted),
                                          timeout=self.timeout)
        except asyncio.TimeoutError:
            raise DriverError(
                "%s did not finish within %g seconds, so the attempt was "
                "given up rather than left running"
                % (self.address, self.timeout))


    def _client(self):
        if self.client_factory is not None:
            return self.client_factory(self.address, self.timeout)
        try:
            from bleak import BleakClient
        except ImportError:
            raise DriverError(
                "the abc_bms driver needs bleak (apt install python3-bleak)")
        return BleakClient(self.address, timeout=self.timeout)

    async def _exchange(self, wanted):

        import asyncio

        messages = {}
        arrived = asyncio.Event()
        #: The message identifier of each valid frame, in the order they came.
        replies = []

        def on_notify(_sender, data):
            reason = frame_is_valid(data)
            if reason:
                return          # a damaged frame is resent; a run of them times out
            replies.append(collect(messages, data))
            arrived.set()

        asked = []
        try:
            async with connected(self._client()) as client:
                await client.start_notify(NOTIFY_UUID, on_notify)
                for code, _ in wanted:
                    asked.append(len(replies))
                    await client.write_gatt_char(WRITE_UUID, command(code),
                                                 response=False)
                    # Cell voltages arrive as several frames, so waiting for
                    # the first reply is not enough. Wait for quiet instead.
                    await self._wait_for_quiet(arrived)
                await client.stop_notify(NOTIFY_UUID)
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError("cannot read %s: %s" % (self.address, exc))

        if not messages:
            raise DriverError(
                "%s connected but sent nothing. The pack may be asleep, or "
                "another device may hold the one connection it allows"
                % self.address)

        unanswered = unanswered_commands(wanted, asked, replies)

        if unanswered:
            # Published as a field rather than only logged, so that a pack
            # answering some commands and not others is visible on a dashboard
            # instead of looking healthy with fields quietly absent.
            messages[UNANSWERED] = unanswered
            sys.stderr.write(
                "%s did not answer command(s) %s\n"
                % (self.address, ", ".join("%#04x" % c for c in unanswered)))

        return messages

    async def _wait_for_quiet(self, arrived):
        """Wait until frames stop arriving, rather than for a fixed count."""
        import asyncio
        deadline = self.timeout
        while deadline > 0:
            arrived.clear()
            try:
                await asyncio.wait_for(arrived.wait(), timeout=self.settle)
            except asyncio.TimeoutError:
                return
            deadline -= self.settle

    def close(self):
        """Nothing to release: the connection closes with its context."""

"""JBD battery management systems over Bluetooth low energy.

Sold as JBD, Jiabaida, Overkill Solar, Xiaoxiang and under a long list of
battery brands including Chins. Named after the protocol rather than any of
them, because the protocol is the thing that is the same.

Unlike the ABC-BMS packs, this protocol is published: Overkill Solar hosts the
specification openly and several independent implementations agree on it. So
the offsets here are documented rather than inferred, and were confirmed
against a pack on first contact.

How it works
------------
Serial over Bluetooth again, but a different arrangement: service ``ff00``,
write commands to ``ff02``, receive notifications on ``ff01``.

A command is seven bytes::

    DD A5 <register> 00 <checksum, 2 bytes> 77

A reply has the same shape with a status byte and a payload::

    DD <register> <status> <length> <payload...> <checksum, 2 bytes> 77

Everything is BIG endian, which is the opposite of the ABC-BMS packs and the
easiest mistake to make when working on both.

Three registers are worth reading:

    0x03  basic information: voltage, current, capacity, cycles, state of
          charge, protection flags, switch states, temperatures
    0x04  cell voltages, two bytes each
    0x05  a hardware identification string

Reassembly
----------
A reply is not one notification. The basic information reply arrives as three,
because it is longer than a Bluetooth low energy packet. The length byte says
how much to expect, so frames are accumulated until complete rather than
assumed to arrive whole. A reader that treats each notification as a frame
sees a valid first fragment and silently loses two thirds of the fields.
"""

import struct
import sys

from ..duration import seconds as _seconds
from .base import Driver, DriverError, connected, required, run_abandonable

SERVICE_UUID = "0000ff00-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"

START = 0xDD
END = 0x77
REQUEST = 0xA5

#: Registers worth reading, and what each is called in the output.
BASIC, CELLS, HARDWARE = 0x03, 0x04, 0x05
READ_REGISTERS = (BASIC, CELLS, HARDWARE)

#: Everything before the payload: start, register, status, length.
HEADER = 4
#: Everything after it: two checksum bytes and the end marker.
TRAILER = 3

#: A pack numbers its cells from one and has at least this many. Fewer is a
#: misread rather than a battery.
MIN_CELLS = 2
MAX_CELLS = 32

#: Kelvin, in tenths, is how temperatures arrive. Water freezes at 2731.
KELVIN_TENTHS_AT_ZERO_C = 2731

#: Bounds exist to catch an offset that moved, not to judge a battery.
LIMITS = {
    "pack_volts": (0.5, 120.0),
    "pack_amps": (-600.0, 600.0),
    "remaining_capacity_ah": (0.0, 2000.0),
    "design_capacity_ah": (0.1, 2000.0),
    "cycles": (0.0, 65000.0),
    "state_of_charge_pct": (0.0, 100.0),
}


def checksum(body):
    """The two byte checksum JBD puts before the end marker.

    The sum of the length byte and the payload, negated, as an unsigned
    sixteen bit value.
    """
    return (0x10000 - sum(body)) & 0xFFFF


def command(register):
    """Build a read request for one register."""
    body = bytes([register, 0x00])
    return bytes([START, REQUEST]) + body + struct.pack(">H", checksum(body)) + bytes([END])


def frames(buffer):
    """Pull every complete reply out of a buffer, leaving the remainder.

    Returns a list of frames and whatever bytes are left over.

    This is where a naive reader goes wrong. A reply longer than one Bluetooth
    packet arrives in pieces, and each piece looks like data. The length byte
    is what says when a frame is finished, so it is believed rather than the
    packet boundary.
    """
    out = []
    data = bytes(buffer)

    while True:
        start = data.find(bytes([START]))
        if start < 0:
            return out, b""
        data = data[start:]
        if len(data) < HEADER:
            return out, data

        length = data[3]
        total = HEADER + length + TRAILER
        if len(data) < total:
            return out, data                 # wait for the rest

        frame, data = data[:total], data[total:]
        if frame[-1] == END:
            out.append(frame)
        else:
            # Not a frame after all. Step over the false start marker rather
            # than discarding everything after it.
            data = frame[1:] + data


def frame_is_valid(frame):
    """Why a reply cannot be trusted, or None if it can."""
    if len(frame) < HEADER + TRAILER:
        return "only %d bytes" % len(frame)
    if frame[0] != START or frame[-1] != END:
        return "not delimited by %#04x and %#04x" % (START, END)
    if frame[2] != 0x00:
        return "the pack reported status %#04x" % frame[2]

    length = frame[3]
    if len(frame) != HEADER + length + TRAILER:
        return "says %d payload bytes but carries %d" % (
            length, len(frame) - HEADER - TRAILER)

    body = frame[3:HEADER + length]
    if struct.unpack(">H", frame[-3:-1])[0] != checksum(body):
        return "checksum does not match"
    return None


def payload(frame):
    """The payload of a validated frame."""
    return frame[HEADER:HEADER + frame[3]]


def _signed(body, offset):
    return struct.unpack_from(">h", body, offset)[0]


def _unsigned(body, offset):
    return struct.unpack_from(">H", body, offset)[0]


def parse_basic(body):
    """Register 0x03. Everything scalar about the pack."""
    if len(body) < 23:
        raise DriverError("basic information is %d bytes, too short" % len(body))

    out = {
        "pack_volts": _unsigned(body, 0) / 100.0,
        "pack_amps": _signed(body, 2) / 100.0,
        "remaining_capacity_ah": _unsigned(body, 4) / 100.0,
        "design_capacity_ah": _unsigned(body, 6) / 100.0,
        "cycles": float(_unsigned(body, 8)),
        "protection_flags": float(_unsigned(body, 16)),
        # Which cells the management system is actively balancing, as a
        # bitfield across two sixteen bit words. Zero means none. Worth
        # having on a site where cell balance is what kills packs.
        "balancing_flags": float((_unsigned(body, 14) << 16) | _unsigned(body, 12)),
        "state_of_charge_pct": float(body[19]),
        # Bit 0 is the charge switch, bit 1 the discharge switch.
        "charge_mosfet_on": float(body[20] & 0x01),
        "discharge_mosfet_on": float(bool(body[20] & 0x02)),
        "cell_count": float(body[21]),
        "temperature_sensors": float(body[22]),
    }

    # Temperatures follow the sensor count, in tenths of a Kelvin. The count
    # says how many, so a pack with three reports three.
    for index in range(body[22]):
        at = 23 + index * 2
        if at + 2 > len(body):
            break
        celsius = (_unsigned(body, at) - KELVIN_TENTHS_AT_ZERO_C) / 10.0
        if -40.0 <= celsius <= 90.0:
            out["temp_%d" % (index + 1)] = round(celsius * 9.0 / 5.0 + 32.0, 1)

    # Bytes after the last temperature are not part of the standard reply.
    # Some packs carry extra state there, such as a heater, so each byte is
    # published as it came, to be matched against what the pack's own display
    # shows. Byte 0 is the first one past the temperatures.
    after = 23 + body[22] * 2
    for index, value in enumerate(body[after:]):
        out["extra_byte_%d" % index] = float(value)

    rejected = []
    for name, (low, high) in LIMITS.items():
        if name in out and not low <= out[name] <= high:
            rejected.append("%s=%g" % (name, out.pop(name)))
    if rejected:
        out["rejected_fields"] = ", ".join(rejected)

    # Voltage anchors the rest, exactly as it does for the other battery
    # driver: current reads near zero on a resting pack, so a frame of noise
    # would otherwise leave a plausible-looking value behind.
    if "pack_volts" not in out:
        raise DriverError(
            "no plausible pack voltage, so nothing in this frame is trusted%s"
            % ("; " + out["rejected_fields"] if rejected else ""))
    return out


def cell_voltages(body):
    """Register 0x04. Two bytes per cell, big endian, in millivolts.

    No index accompanies a cell here, unlike the ABC-BMS packs, so position is
    the only thing identifying one. That makes the length the whole check: an
    odd number of bytes, or an implausible count, means this is not what it
    claims to be.
    """
    if len(body) < MIN_CELLS * 2 or len(body) % 2:
        return []

    count = len(body) // 2
    if not MIN_CELLS <= count <= MAX_CELLS:
        return []

    cells = [_unsigned(body, i * 2) for i in range(count)]
    if not all(1000 <= mv <= 5000 for mv in cells):
        return []
    return cells


def parse(messages):
    """Turn the gathered replies into published values."""
    if BASIC not in messages:
        raise DriverError(
            "the pack sent no basic information%s"
            % (", only %s" % ", ".join("%#04x" % r for r in sorted(messages))
               if messages else ""))

    out = parse_basic(messages[BASIC])

    cells = cell_voltages(messages.get(CELLS, b""))
    if cells:
        out["cell_count"] = float(len(cells))
        out["cell_min_volts"] = round(min(cells) / 1000.0, 3)
        out["cell_max_volts"] = round(max(cells) / 1000.0, 3)
        out["cell_spread_volts"] = round((max(cells) - min(cells)) / 1000.0, 3)
        for number, millivolts in enumerate(cells, start=1):
            out["cell_%02d_volts" % number] = round(millivolts / 1000.0, 3)

    out["commands_unanswered"] = float(
        len([r for r in READ_REGISTERS if r not in messages]))
    return out


def corrected_charge(fields, capacity_ah, rated_ah):
    """The pack's state of charge from its amp-hours and a capacity worked out
    from use, replacing the pack's own percent.

    The pack counts amp-hours from its last anchor: zero at its low cutoff,
    and its rated capacity when it declares itself full. If the cells hold
    less than the rated figure, a count that restarts at the rating at full
    is too high by the difference for the whole discharge that follows, and
    reads 100% while the cells are still short of full. So the rating less
    the real capacity is taken off, and the rest is a fraction of the real
    capacity.

    `rated_ah` is the rating the pack carried when the capacity was worked
    out. The larger of that and the rating the pack reports now is the one
    taken off. If the rating has been changed, what the pack did with its
    count is not known: it may have kept it, rescaled it, or restarted it at
    the new rating at its next full charge. The larger rating is a safe
    offset for each, so the figure can read low but not high until the node
    file is brought up to date.

    Counting up from a low cutoff has no such offset, so this reads low until
    the next full charge. That is the safe direction for a charge figure that
    decides what to switch off.

    The figure rests on one fixed capacity, `capacity_ah`, and nothing here
    measures the cells again. It reads low after the pack counts up from its
    low cutoff, until the pack next declares itself full. It can read high
    when the pack is cold, because cold cells deliver fewer amp-hours than
    the fixed capacity says.

    Returns (percent, offset, rating_changed), or (None, None, None) when the
    amp-hours or the rating are missing, so that a charge is never worked out
    from a number the pack did not give.
    """
    remaining = fields.get("remaining_capacity_ah")
    design = fields.get("design_capacity_ah")
    if remaining is None or design is None:
        return None, None, None
    offset = max(0.0, max(rated_ah, design) - capacity_ah)
    held = min(capacity_ah, max(0.0, remaining - offset))
    return (round(100.0 * held / capacity_ah), offset,
            abs(design - rated_ah) > 0.5)


def hardware_name(body):
    """Register 0x05, an identification string."""
    return bytes(body).decode("ascii", "replace").strip("\x00 ")


class JbdDriver(Driver):
    """A pack whose management system speaks JBD, read over Bluetooth."""

    description = "JBD battery management system over Bluetooth (Chins and others)"
    needs_bluetooth = True
    slow_read = True
    # Connect, read, disconnect. These accept one connection at a time, so a
    # held link locks the owner out of the vendor application.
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
        self.transport = self.params.get("transport")
        # What the cells really hold, in amp-hours, when it is less than the
        # pack's rating, and the rating the pack carried when that was worked
        # out. With both set, state_of_charge_pct is worked out from the
        # pack's amp-hours and these, and the pack's own percent is kept as
        # bms_state_of_charge_pct. Unset, the pack's percent is published
        # as it is.
        self.capacity_ah = self.params.get("capacity_ah")
        self.rated_ah = self.params.get("rated_ah")
        if self.capacity_ah is not None or self.rated_ah is not None:
            for key in ("capacity_ah", "rated_ah"):
                value = self.params.get(key)
                if (isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not 1.0 <= value <= 2000.0):
                    raise DriverError(
                        "device %r %s must be a number of amp-hours from 1 "
                        "to 2000, and capacity_ah needs rated_ah with it, "
                        "found %r" % (name, key, value))
            self.capacity_ah = float(self.capacity_ah)
            self.rated_ah = float(self.rated_ah)

    def _exchange(self, registers):
        transport = self.transport or _BleakTransport(
            self.address, self.timeout, self.settle)
        try:
            return transport.exchange(registers)
        finally:
            if transport is not self.transport:
                transport.close()

    def read(self):
        out = parse(self._exchange(READ_REGISTERS))
        if self.capacity_ah is None:
            return out
        own = out.pop("state_of_charge_pct", None)
        if own is not None:
            out["bms_state_of_charge_pct"] = own
        percent, offset, changed = corrected_charge(
            out, self.capacity_ah, self.rated_ah)
        if percent is not None:
            out["state_of_charge_pct"] = float(percent)
            out["capacity_offset_ah"] = round(offset, 2)
            out["capacity_rating_changed"] = 1.0 if changed else 0.0
        return out

    def check(self):
        messages = self._exchange((HARDWARE,))
        body = messages.get(HARDWARE)
        if not body:
            raise DriverError(
                "%s did not identify itself. It may be out of range, or "
                "another device may hold the one connection it allows"
                % self.address)
        return "pack %s answering, %s" % (self.address, hardware_name(body))

    def raw(self):
        """Every reply, for confirming a field against the vendor display."""
        messages = self._exchange(READ_REGISTERS)
        return {("%#04x" % key): bytes(value).hex(" ")
                for key, value in sorted(messages.items())}


class _BleakTransport:
    """Talks to the pack and knows nothing about what the bytes mean."""

    def __init__(self, address, timeout, settle,
                 client_factory=None):
        self.address = address
        self.timeout = timeout
        self.settle = settle
        # Injected by the tests, so the exchange is exercised as
        # written rather than replaced. Production builds a bleak
        # client, so importing this module needs no radio stack.
        self.client_factory = client_factory

    def exchange(self, registers):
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
            lambda: asyncio.run(self._guarded(registers)))

    async def _guarded(self, registers):
        """One deadline over the whole exchange, not just the connect."""
        import asyncio
        try:
            return await asyncio.wait_for(self._exchange(registers),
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
                "the jbd driver needs bleak (apt install python3-bleak)")
        return BleakClient(self.address, timeout=self.timeout)

    async def _exchange(self, registers):

        import asyncio

        messages = {}
        buffer = bytearray()
        arrived = asyncio.Event()
        #: The register each valid reply carried, in the order they came.
        replies = []

        def on_notify(_sender, data):
            # Appended rather than parsed, because one reply spans several
            # notifications and only the length byte says where it ends.
            buffer.extend(data)
            complete, rest = frames(buffer)
            buffer[:] = rest
            for frame in complete:
                if frame_is_valid(frame) is None:
                    messages[frame[1]] = payload(frame)
                    replies.append(frame[1])
                    arrived.set()

        def silent(asked):
            """The registers no reply of their own answered since they were
            asked. A reply carries its register, so one that arrives after
            the settle gap is credited to the request it answers and never
            to the request that happened to be waiting."""
            return [register for register, start in asked
                    if register not in replies[start:]]

        try:
            async with connected(self._client()) as client:
                await client.start_notify(NOTIFY_UUID, on_notify)
                async def ask(register):
                    start = len(replies)
                    await client.write_gatt_char(
                        WRITE_UUID, command(register), response=False)
                    await self._wait_for_quiet(arrived)
                    return register, start

                unanswered = silent([await ask(register)
                                     for register in registers])
                # The first request after connecting is the one a pack most
                # often lets go by, so an unanswered register is asked again.
                unanswered = silent([await ask(register)
                                     for register in unanswered])
                await client.stop_notify(NOTIFY_UUID)
        except DriverError:
            raise
        except Exception as exc:                  # noqa: BLE001
            raise DriverError("cannot read %s: %s" % (self.address, exc))

        if not messages:
            raise DriverError(
                "%s connected but sent nothing usable. The pack may be "
                "asleep, or another device may hold the one connection it "
                "allows" % self.address)

        if unanswered:
            sys.stderr.write(
                "%s did not answer register(s) %s\n"
                % (self.address, ", ".join("%#04x" % r for r in unanswered)))
        return messages

    async def _wait_for_quiet(self, arrived):
        """Wait until replies stop arriving rather than for a fixed count."""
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

"""Coulomb-counting battery shunts that speak the QinLan protocol.

Named after the protocol rather than the brand, for the same reason as the
other battery drivers here: the shunt, its Bluetooth module and its phone
application are sold under several names, and the protocol is the only part
that stays still.

The protocol was reverse engineered for interoperability, from the vendor's
own Android application, so that a device the owner owns can be read by
software the owner runs. Nothing here is copied from that application: this
is an independent implementation of a wire format, and the command set and
record layout were then confirmed against real hardware, which is what the
rest of this file is about.

How it works
------------
A serial-over-Bluetooth arrangement: service ``ffe0``, with ``ffe1`` used for
both writing and notifications.

A request is two bytes: a command and the device's bus address. The address
is the value the application calls the device address, and it matters. A
request carrying the wrong address is ignored in silence, which is why this
device looks dead to anyone probing it without knowing the number.

A reply echoes both bytes and then carries its payload, big-endian
throughout.

    F8  password      4 bytes
    FB  live values   24 bytes
    FC  accumulated   37 bytes
    FE  settings      30 bytes

The echoed command and address take the place of a checksum. There is none.

What is certain and what is not
-------------------------------
Every field published below was confirmed against the hardware, most of them
twice:

* The password reply returns the number set in the application, which proves
  the framing and the big-endian integer encoding together.
* Configured capacity and the shunt rating read back the values the site
  already records by other means.
* Remaining capacity falls at exactly the rate the current field implies.
  Those two readings are independent, so their agreement confirms the
  scaling of both.
* Reported state of charge matches remaining capacity divided by configured
  capacity.

The direction is bytes 20 and 21, read as one value: 1 while charging, 0
while discharging. Confirmed the same way as the magnitude. Over four
samples 29.6 seconds apart with the bank charging, remaining capacity rose
by 0.210, 0.210 and 0.209 Ah, which is 25.6, 25.6 and 25.5 A, while the
current field read 25.5 to 25.8 A. Every discharging sample reads 0 there
and loses capacity at the matching rate.

Current is published signed, positive into the battery, which is what the
charge controller and the battery management systems here already do.

The other twenty-four commands that write a value are deliberately absent. They
include the factory reset, the accumulated-data clear and the zero-current
calibration, and sending one by mistake destroys the counter history this
device exists to keep.

One write is allowed, and only that one: the battery state of charge, command
``E6``, sent as ``F9``, the bus address, the command and a 32-bit big-endian
percent. It is made in two ways, when the load controller leaves a request
file. A lowering request sets the count to a figure the bank can hold, and only
lowers it, by at most 40 points. A sync request sets the count to 100, and only
raises it, by at most 40 points, while the shunt reads a charging voltage.
The write is never made on the driver's own initiative. It never writes 0, is
made at most once in twenty hours for each kind, and is refused if the request
is more than ten minutes old or the shunt's reading cannot be cross-checked.
Every other write command is unencodable: the transport builds this one frame
from a percent and nothing else.
"""

import fcntl
import json
import os
import sys
import time

from ..duration import seconds as _seconds
from .base import Driver, DriverError, connected, required, run_abandonable

SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
#: Written to and subscribed on. This device uses one characteristic for
#: both, which is why writing to its neighbours produces silence or a bare
#: error string from the Bluetooth module rather than an answer.
IO_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"

#: The lowest and highest bus address the device will accept.
MIN_ADDRESS, MAX_ADDRESS = 1, 255
DEFAULT_ADDRESS = 1

PASSWORD = 0xF8
LIVE = 0xFB
ACCUMULATED = 0xFC
SETTINGS = 0xFE

#: Every reply is a fixed size, so a reader can tell a complete frame from a
#: partial one with no terminator and no length byte to read.
FRAME_LENGTH = {PASSWORD: 4, LIVE: 24, ACCUMULATED: 37, SETTINGS: 30}

#: Commands a reading sends. Reads only. Nothing in this module writes.
READ_COMMANDS = (LIVE, SETTINGS)
IDENTITY_COMMAND = PASSWORD

#: Key under which the transport records commands that brought no reply. Not
#: a command byte: no device sends this.
UNANSWERED = "unanswered"

#: How much unrecognised traffic the reader will hold before discarding it.
#: A faulty module that chatters would otherwise grow this without limit, on
#: a machine with a few hundred megabytes of memory and nobody nearby to
#: reboot it. Several times the longest reply, so a real record is never lost
#: to the cap.
MAX_BUFFER_BYTES = 8 * max(FRAME_LENGTH.values())

#: Quiet gaps to allow before deciding a command brought no reply. Counted in
#: gaps rather than measured as one deadline, and reset whenever anything
#: arrives, so a record that takes many notifications is gathered in full
#: while a silent command still gives up quickly and leaves time for the
#: next one.
REPLY_GAPS = 3



class Field:
    """One value inside a reply frame.

    Declared rather than coded, so that correcting an offset against real
    hardware is a one-line change instead of surgery on a parser.
    """

    def __init__(self, name, command, offset, length, signed=False,
                 scale=1.0, shift=0.0, low=None, high=None):
        self.name = name
        self.command = command
        self.offset = offset
        self.length = length
        self.signed = signed
        self.scale = scale
        self.shift = shift
        self.low = low
        self.high = high

    def read(self, frame):
        raw = frame[self.offset:self.offset + self.length]
        if len(raw) != self.length:
            return None
        value = int.from_bytes(raw, "big", signed=self.signed)
        # Always a float. InfluxDB refuses a field whose type changes between
        # writes, so a field with a whole-number scale must not publish an
        # integer the first time it happens to read one.
        return float(value * self.scale + self.shift)

    def plausible(self, value):
        if value is None:
            return False
        if self.low is not None and value < self.low:
            return False
        if self.high is not None and value > self.high:
            return False
        return True


#: Bounds are deliberately wide. They exist to catch an offset that is wrong
#: by a byte, not to judge the health of a battery.
FIELDS = (
    # Magnitude. The sign comes from the direction field below, and the
    # signed value is what gets published.
    Field("amps_magnitude", LIVE, 2, 2, scale=0.01, low=0.0, high=600.0),
    Field("shunt_volts", LIVE, 4, 2, scale=0.01, low=4.0, high=120.0),
    Field("starter_volts", LIVE, 6, 2, scale=0.01, low=0.0, high=120.0),
    Field("cumulative_energy_wh", LIVE, 8, 4, scale=1.0, low=0.0, high=1e9),
    Field("remaining_capacity_ah", LIVE, 12, 4, scale=0.001, low=0.0, high=2000.0),
    # Counted up once every 59 seconds across a timed series, so minutes.
    # The application calls it running time. What it counts from is not
    # established: two separate observations put the origin at the moment
    # the current last changed direction, but that is not proven, so the
    # name says what it measures and not what it means.
    Field("running_time_minutes", LIVE, 16, 4, low=0.0, high=4.3e9),
    # 1 charging, 0 discharging. Only those two values are known, so a
    # third means the layout moved and the whole reading is refused.
    Field("charging", LIVE, 20, 2, low=0.0, high=1.0),
    Field("state_of_charge_pct", LIVE, 22, 1, low=0.0, high=100.0),

    Field("configured_capacity_ah", SETTINGS, 2, 2, scale=0.1,
          low=1.0, high=6500.0),
    Field("shunt_rating_amps", SETTINGS, 22, 2, low=1.0, high=1000.0),
)

#: How far the device's own state of charge may sit from the figure implied
#: by its remaining and configured capacity before the reading is refused.
#: The two are rounded differently and the device reports whole percent, so
#: they never match exactly. A disagreement larger than this means an offset
#: moved, which is the failure this check exists to catch.
SOC_TOLERANCE_PCT = 5.0

#: The fields the cross-check needs. If one of these is read but refused,
#: the check cannot run, and a reading that cannot be checked is not
#: published. Absent is different from refused: a command that went
#: unanswered leaves nothing to check and is reported as such.
CROSS_CHECK_FIELDS = frozenset(
    ("remaining_capacity_ah", "configured_capacity_ah", "state_of_charge_pct"))

#: Fields whose implausibility says the record is not what it was taken to
#: be, rather than one number being odd. Dropping one of these and
#: publishing the rest would leave a dashboard looking healthy with the
#: current missing, which is the quiet failure this driver exists to avoid.
#: The direction is here because only two values are known: a third means
#: the layout moved, and then nothing read from it can be trusted.
REFUSE_IF_REJECTED = frozenset(CROSS_CHECK_FIELDS | {"charging"})


def request(command, address):
    """Build one request: the command and the device's bus address.

    Only the four commands that ask for a record can be encoded. The other
    twenty-five set or clear something, and among them are the factory
    reset, the accumulated-data clear and the zero-current calibration,
    which destroy counter history that cannot be recovered. Refusing here
    means no caller can send one, whatever it passes, rather than relying on
    every caller to be careful.
    """
    if command not in FRAME_LENGTH:
        raise DriverError(
            "%#04x is not a read command, and this driver sends no others"
            % command)
    if not MIN_ADDRESS <= address <= MAX_ADDRESS:
        raise DriverError(
            "device address %r is outside %d to %d"
            % (address, MIN_ADDRESS, MAX_ADDRESS))
    return bytes([command, address])


#: The prefix of a write, and the one command it is allowed to carry.
WRITE_PREFIX = 0xF9
SOC_COMMAND = 0xE6

#: The lowest and highest percent a state-of-charge write may carry. A write
#: of 100 is the vendor application's "synchronize" button. It is built only
#: for a request that asks for a sync, and every other write lowers the count
#: to a whole percent from 1 to 99.
MIN_WRITE_PCT, MAX_WRITE_PCT = 1, 99
SYNC_PCT = 100

#: How long a request stays good, the least time between two writes of the
#: same kind, and the most a write may move the count by. A request is acted
#: on at a poll, so ten minutes is several polls. The limits are a last check
#: on a request drawn from a pack that misreports: a count too far from the
#: shunt's own is refused, and corrected by hand. A sync also needs the shunt
#: to read a charging voltage, which is a check on the request and not a
#: judgment of its own: the controller decides that the bank is full.
REQUEST_MAX_AGE = 600.0
MIN_WRITE_GAP = 20 * 3600.0
MAX_DROP_PCT = 40
MAX_RAISE_PCT = 40
MIN_SYNC_VOLTS = 13.6
MAX_SYNC_AMPS = 5.0


def soc_write_frame(address, percent):
    """The one write this driver can encode: a battery state of charge.

    Nothing else can be built. A percent that is not a whole number from
    MIN_WRITE_PCT to MAX_WRITE_PCT, or SYNC_PCT, or a bus address outside the
    device's range, is refused here, whatever the caller passes.
    """
    if (isinstance(percent, bool) or not isinstance(percent, int)
            or not (MIN_WRITE_PCT <= percent <= MAX_WRITE_PCT
                    or percent == SYNC_PCT)):
        raise DriverError(
            "a state of charge write carries a whole number from %d to %d, "
            "or %d, found %r" % (MIN_WRITE_PCT, MAX_WRITE_PCT, SYNC_PCT,
                                 percent))
    if (isinstance(address, bool) or not isinstance(address, int)
            or not MIN_ADDRESS <= address <= MAX_ADDRESS):
        raise DriverError(
            "device address %r is outside %d to %d"
            % (address, MIN_ADDRESS, MAX_ADDRESS))
    return bytes([WRITE_PREFIX, address, SOC_COMMAND]) + percent.to_bytes(
        4, "big")


def frame_is_valid(frame, command, address):
    """Whether a reply answers this request. Returns a reason, or None."""
    expected = FRAME_LENGTH.get(command)
    if expected is not None and len(frame) != expected:
        return "expected %d bytes, got %d" % (expected, len(frame))
    if len(frame) < 2:
        return "too short to carry a command and an address"
    if frame[0] != command:
        return "answers %#04x, not %#04x" % (frame[0], command)
    if frame[1] != address:
        return "addressed to %d, not %d" % (frame[1], address)
    return None


def take_frame(buffer, command, address):
    """Pull one valid reply out of the buffer, or return None.

    Taking the first command byte found is not enough. A command byte is an
    ordinary value that also occurs inside a payload: a current of 2.54 A is
    0x00FE, and 0xFE is the settings command. The tail of an earlier reply
    sitting in the buffer therefore offers false starts, and locking on to
    one consumes part of the real reply and loses both.

    So every candidate is validated, and one that fails is stepped past
    rather than ending the search, because the real reply may be behind it.

    Bytes before the chosen candidate are discarded. A candidate that is
    still arriving is kept, because the rest of it may yet come.

    There is no checksum in this protocol, so a payload that happens to hold
    the right command and address followed by enough bytes cannot be told
    from a reply here. That is what the plausibility bounds and the
    cross-check in parse() are for: the last defence against a wrong number
    is refusing to publish it, not framing.
    """
    expected = FRAME_LENGTH.get(command)
    if expected is None:
        return None

    start = 0
    while start < len(buffer):
        # A fast path only. Validation below rejects the same positions, so
        # removing this changes how long the scan takes and nothing else.
        if buffer[start] != command:
            start += 1
            continue
        if len(buffer) - start < expected:
            break                       # a candidate that is still arriving
        candidate = bytes(buffer[start:start + expected])
        if frame_is_valid(candidate, command, address) is None:
            del buffer[:start + expected]
            return candidate
        start += 1                      # a false start; look behind it

    del buffer[:start]
    return None


def password(frame):
    """The communication password the device reports, as written."""
    if not frame or len(frame) < FRAME_LENGTH[PASSWORD]:
        return None
    return int.from_bytes(bytes(frame[2:4]), "big")


def parse(messages):
    """Turn gathered replies into published values.

    A value outside its plausible range is dropped rather than published,
    because the commonest cause is an offset that is wrong by a byte, and a
    wrong number in the database is worse than a missing one.
    """
    out = {}
    rejected = []
    rejected_names = set()

    for field in FIELDS:
        frame = messages.get(field.command)
        if not frame:
            continue
        value = field.read(frame)
        if field.plausible(value):
            out[field.name] = value
        elif value is not None:
            rejected.append("%s=%g" % (field.name, value))
            rejected_names.add(field.name)

    # Current, signed, positive into the battery. The device reports a
    # magnitude and a direction separately, and a magnitude on its own
    # invites a dashboard to add a discharge to a charge.
    magnitude = out.pop("amps_magnitude", None)
    charging = out.get("charging")
    if magnitude is not None and charging is not None:
        # Written this way so a resting bank reads 0.0 rather than -0.0,
        # which is the same number and looks like a sign bug on a dashboard.
        out["shunt_amps"] = magnitude if charging else 0.0 - magnitude
    elif magnitude is not None:
        rejected.append("amps_magnitude=%g with no direction" % magnitude)

    # Voltage is the anchor for trusting the rest. Current cannot be
    # range-checked usefully, because a resting bank really does read near
    # zero, so a frame of noise leaves a plausible-looking current behind and
    # the reading would claim success on the strength of it. A bank that
    # answers at all has a voltage inside its own chemistry's range.
    if "shunt_volts" not in out:
        raise DriverError(
            "no plausible voltage, so nothing read is trusted%s" % (
                "; out of range: " + ", ".join(rejected) if rejected else ""))

    # Two readings of the same quantity, arriving in different records and
    # scaled differently. They agree only if both offsets are right, which
    # makes this the strongest check available without a checksum.
    remaining = out.get("remaining_capacity_ah")
    capacity = out.get("configured_capacity_ah")
    reported = out.get("state_of_charge_pct")
    if remaining is not None and capacity and reported is not None:
        implied = remaining / capacity * 100.0
        if abs(implied - reported) > SOC_TOLERANCE_PCT:
            raise DriverError(
                "state of charge %.0f%% disagrees with %.3f Ah of %.1f Ah "
                "(%.0f%%), so an offset has moved"
                % (reported, remaining, capacity, implied))
        out["implied_state_of_charge_pct"] = round(implied, 1)

    # A cross-check that was skipped proves nothing, and it is skipped
    # exactly when one of its inputs was refused. A layout shifted by a byte
    # does that: remaining capacity goes out of range, the check never runs,
    # and a plausible-looking voltage and current are published anyway. So a
    # reading that lost a cross-check input is refused whole.
    refused = REFUSE_IF_REJECTED & rejected_names
    if refused:
        raise DriverError(
            "%s out of range, so the record is not what it is taken to be "
            "and nothing read from it is trusted" % ", ".join(sorted(refused)))

    out["commands_unanswered"] = float(len(messages.get(UNANSWERED) or []))
    if rejected:
        out["rejected_fields"] = ", ".join(rejected)
    return out


class QinlanDriver(Driver):
    """A coulomb-counting battery shunt, read over Bluetooth."""

    description = "coulomb-counting battery shunt over Bluetooth (QinLan protocol)"
    needs_bluetooth = True
    # A cold Bluetooth connect alone takes 10 to 40 seconds, and each reading
    # sends two commands and waits for quiet after each.
    slow_read = True
    # Connect, read and disconnect each time rather than holding the link:
    # these modules accept one connection at a time, so a held connection
    # locks the vendor's phone application out of the shunt.
    modes = ("poll",)

    def __init__(self, name, params, tags):
        Driver.__init__(self, name, params, tags)
        self.address = required(self.params, "address", name)
        # The bus address, which is part of every request. A node file that
        # omits it gets the factory value, which is what an untouched device
        # answers to.
        self.device_address = int(self.params.get("device_address",
                                                  DEFAULT_ADDRESS))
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
        # Where the load controller leaves a request to change the count, and
        # where this driver keeps what it did about one. Both absent means no
        # write is ever made.
        self.request_file = self.params.get("soc_request_file")
        self.record_file = self.params.get("soc_record_file")
        if bool(self.request_file) != bool(self.record_file):
            raise DriverError(
                "device %r needs soc_request_file and soc_record_file "
                "together, or neither" % name)
        self._clock = self.params.get("clock") or time.time

    def _exchange(self, commands):
        transport = self.transport or _BleakTransport(
            self.address, self.device_address, self.timeout, self.settle,
            self.params.get("client_factory"))
        try:
            return transport.exchange(commands)
        finally:
            if transport is not self.transport:
                transport.close()

    def read(self):
        out = parse(self._exchange(READ_COMMANDS))
        if self.request_file:
            out.update(self._serve_soc_request(out))
        return out

    def _serve_soc_request(self, live):
        """Carry out the controller's request to change the count, if it
        meets every rule, and report what was done.

        Nothing here may cost the reading: any failure to keep the record is
        reported and the poll goes on. An attempt is recorded, durably,
        before the frame is sent, and a write is not sent when that record
        cannot be kept, so a failure after the send cannot reopen the
        twenty hours. A write the transport refuses before taking the frame
        takes the attempt back, and the request waits for a later poll.
        """
        try:
            return self._serve(live)
        except (OSError, ValueError, OverflowError) as exc:
            sys.stderr.write("state of charge request: %s\n" % exc)
            return {}

    def _serve(self, live):
        # One decision at a time across processes, so a hand poll that
        # overlaps the collector cannot authorize a second write.
        directory = os.path.dirname(self.record_file) or "."
        os.makedirs(directory, exist_ok=True)
        # Read-only, so a lock file made by another user can still be
        # locked. flock works on any open descriptor.
        fd = os.open(self.record_file + ".lock", os.O_RDONLY | os.O_CREAT,
                     0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # Another process is deciding or sending. It serves the
                # request, so this poll just reports the reading.
                return {}
            return self._serve_locked(live)
        finally:
            os.close(fd)

    def _serve_locked(self, live):
        record, damaged = _read_record(self.record_file)
        now = self._clock()
        if os.path.exists(self.request_file):
            request = _read_json(self.request_file)
            reason = ("the request file is not readable" if request is None
                      else "the record of the last write cannot be read"
                      if damaged else self._refusal(request, live, record,
                                                    now))
            if reason is not None:
                refused = dict(record, last_refusal=reason,
                               last_refusal_at=now)
                if not damaged:
                    # A damaged record is left as it is, so that it keeps
                    # refusing until it is repaired.
                    self._keep(refused)
                record = refused
                _remove(self.request_file)
            else:
                record = self._write_attempt(request, live, record, now)
        return self._published(record)

    def _write_attempt(self, request, live, record, now):
        percent = request["percent"]
        kind = _kind(request)
        carried = {}
        if _last_write(record, "lower") is not None and (
                "last_lower_at" not in record):
            # A record from before kinds were kept holds a lowering write's
            # time only as last_write_at, which this attempt replaces.
            carried["last_lower_at"] = record["last_write_at"]
        attempt = dict(record, **carried)
        attempt.update(last_write_at=now, last_write_percent=percent,
                       last_write_was=live.get("state_of_charge_pct"),
                       last_write_confirmed=None, last_write_kind=kind)
        attempt["last_%s_at" % kind] = now
        try:
            self._keep(attempt)
        except OSError as exc:
            sys.stderr.write("state of charge write not sent, because its "
                             "record cannot be kept: %s\n" % exc)
            return record
        if _read_json(self.request_file) != request:
            # Withdrawn or replaced while the record was kept. The controller
            # no longer asks, so nothing is sent.
            self._keep(dict(record))
            return record
        try:
            attempt["last_write_confirmed"] = bool(self._write(
                percent, lambda: _read_json(self.request_file) == request))
        except DriverError as exc:
            # Raised only when the frame was never sent, so the attempt is
            # taken back and the request stays for a later poll.
            sys.stderr.write("state of charge write failed: %s\n" % exc)
            self._keep(dict(record))
            return record
        self._keep(attempt)
        _remove(self.request_file)
        return attempt

    def _keep(self, record):
        _write_json(self.record_file, record)

    @staticmethod
    def _published(record):
        fields = {}
        wrote = _number(record.get("last_write_at"))
        if wrote is not None:
            fields["soc_write_at"] = wrote
            percent = _number(record.get("last_write_percent"))
            if percent is not None:
                fields["soc_write_percent"] = percent
        refused = _number(record.get("last_refusal_at"))
        if (isinstance(record.get("last_refusal"), str)
                and refused is not None
                and (wrote is None or refused > wrote)):
            fields["soc_write_refused"] = record["last_refusal"]
        return fields

    def _refusal(self, request, live, record, now):
        """Why a request must not be carried out, or None."""
        kind = _kind(request)
        percent = request.get("percent")
        if kind == "sync":
            if (isinstance(percent, bool) or not isinstance(percent, int)
                    or percent != SYNC_PCT):
                return "a sync request names %d percent" % SYNC_PCT
        elif (isinstance(percent, bool) or not isinstance(percent, int)
                or not MIN_WRITE_PCT <= percent <= MAX_WRITE_PCT):
            return "the request does not name a whole percent from %d to %d" % (
                MIN_WRITE_PCT, MAX_WRITE_PCT)
        asked = _number(request.get("requested_at"))
        if asked is None or not 0 <= now - asked <= REQUEST_MAX_AGE:
            return "the request is missing its time or is too old"
        current = live.get("state_of_charge_pct")
        implied = live.get("implied_state_of_charge_pct")
        if (live.get("commands_unanswered") != 0 or current is None
                or implied is None):
            return ("the shunt's reading cannot be cross-checked, so it is "
                    "not trusted to say what a write changes")
        low, high = min(current, implied), max(current, implied)
        if kind == "sync":
            volts = live.get("shunt_volts")
            if volts is None or volts < MIN_SYNC_VOLTS:
                return ("the shunt reads under %g volts, which is not a "
                        "charging voltage" % MIN_SYNC_VOLTS)
            amps = live.get("shunt_amps")
            if amps is None or abs(amps) > MAX_SYNC_AMPS:
                return ("the shunt reads more than %g amps either way, which "
                        "is not a full bank" % MAX_SYNC_AMPS)
            if high >= percent:
                return ("the shunt reads %g percent, and a sync only raises "
                        "the count" % high)
            if percent - low > MAX_RAISE_PCT:
                return ("a sync raises the count by at most %d points"
                        % MAX_RAISE_PCT)
        else:
            if percent >= low:
                return ("the shunt reads %g percent, and a write only lowers "
                        "the count" % low)
            if high - percent > MAX_DROP_PCT:
                return ("a write lowers the count by at most %d points"
                        % MAX_DROP_PCT)
        last = _last_write(record, kind)
        if last is not None:
            last = _number(last)
            if last is None:
                return "the record of the last write cannot be read"
            if now - last < MIN_WRITE_GAP:
                return "the count was written less than twenty hours ago"
        return None

    def _write(self, percent, authorize=None):
        transport = self.transport or _BleakTransport(
            self.address, self.device_address, self.timeout, self.settle,
            self.params.get("client_factory"))
        try:
            return transport.write(percent, authorize)
        finally:
            if transport is not self.transport:
                transport.close()

    def check(self):
        messages = self._exchange((IDENTITY_COMMAND,))
        value = password(messages.get(PASSWORD))
        if value is None:
            raise DriverError(
                "%s did not answer at bus address %d. It may be out of range, "
                "another device may be holding the one connection it allows, "
                "or the bus address may differ from the one configured"
                % (self.address, self.device_address))
        # The password is reported rather than printed: it is a credential,
        # and a check that answers at all has already proved the link.
        return ("shunt %s answering at address %d, password set"
                % (self.address, self.device_address))

    def raw(self):
        """Every record the shunt returns, for confirming a field offset."""
        messages = self._exchange(
            (LIVE, ACCUMULATED, SETTINGS))
        out = {("%#04x" % key): bytes(value).hex(" ")
               for key, value in sorted(
                   (k, v) for k, v in messages.items() if isinstance(k, int))}
        unanswered = messages.get(UNANSWERED)
        if unanswered:
            out["unanswered_commands"] = ", ".join("%#04x" % c for c in unanswered)
        return out


def _read_json(path):
    try:
        with open(path) as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _number(value):
    """A finite number as a float, or None for anything else, including a
    value too large to convert."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if number == number and abs(number) != float("inf") else None


def _kind(request):
    """What a request is for: a sync to full, or a lowering write."""
    return "sync" if request.get("reason") == "sync" else "lower"


def _last_write(record, kind):
    """When a write of this kind was last made, as the record holds it. A
    record from before kinds were kept has only last_write_at, and every
    write then was a lowering one."""
    last = record.get("last_%s_at" % kind)
    if last is None and kind == "lower" and "last_write_kind" not in record:
        return record.get("last_write_at")
    return last


def _read_record(path):
    """The record of what was done, and whether it is damaged.

    A missing file is no history. A file that exists and cannot be read as an
    object is damaged, and a damaged record cannot vouch for the twenty
    hours."""
    if not os.path.exists(path):
        return {}, False
    record = _read_json(path)
    if record is None or any(
            key in record and _number(record[key]) is None
            for key in ("last_write_at", "last_lower_at", "last_sync_at")):
        return {}, True
    kind = record.get("last_write_kind")
    if ("last_write_kind" in record and kind is None) or (
            "last_write_kind" not in record
            and record.get("last_write_percent") == SYNC_PCT):
        # A kind that is null, or a full write with no kind, was not written
        # by this driver: lowering writes never carried 100.
        return {}, True
    if kind is not None and (
            kind not in ("lower", "sync")
            or record.get("last_%s_at" % kind) is None
            or record.get("last_%s_at" % kind) != record.get("last_write_at")):
        # A record that names a kind must hold that kind's time, equal to
        # the last write's. Anything else cannot vouch for the twenty hours.
        return {}, True
    return record, False


def _write_json(path, value):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = "%s.%d.tmp" % (path, os.getpid())
    with open(temporary, "w") as handle:
        json.dump(value, handle)
        os.fchmod(handle.fileno(), 0o644)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    # The rename itself must survive a power loss, or an older record
    # comes back and reopens the twenty hours.
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


class _BleakTransport:
    """Talks to the shunt, and knows nothing about what the bytes mean.

    Separated so the protocol above is testable with no Bluetooth stack
    installed, which is most of the value: the parsing is where the mistakes
    are, and the radio is where the slowness is.
    """

    def __init__(self, address, device_address, timeout, settle,
                 client_factory=None):
        self.address = address
        self.device_address = device_address
        self.timeout = timeout
        self.settle = settle
        # Injected by the tests, so that the exchange below is exercised as
        # written rather than replaced. Production builds a bleak client.
        self.client_factory = client_factory
        #: The most bytes ever held at once, and how often the cap had to
        #: throw traffic away. Kept because a module that chatters is a real
        #: fault on a machine with little memory, and "it grew" is the only
        #: evidence of it after the fact.
        self.peak_buffer = 0
        self.overflowed = 0
        self._sent = False

    def exchange(self, commands):
        """Run the exchange on a thread this call is willing to abandon.

        See run_abandonable: the deadline inside the exchange cannot be
        relied on, because cancelling it waits on the same system bus that
        is already wedged when it fires.
        """
        import asyncio
        return run_abandonable(
            self.address, self.timeout,
            lambda: asyncio.run(self._guarded(commands)))

    def write(self, percent, authorize=None):
        """Set the shunt's count to `percent` and say whether the device
        echoed the frame.

        The frame is built here, from a percent, so nothing but a state of
        charge write can reach the wire. A DriverError means the frame was
        never sent, which includes a write the transport refused with an
        error. Once the frame has been handed over, or is in flight when the
        deadline ends the call, this returns, True for an echo and False for
        none, whatever goes wrong afterwards. `authorize`, when
        given, is asked once more after the link is up and before the frame
        goes out, and a false answer means nothing is sent.
        """
        import asyncio
        frame = soc_write_frame(self.device_address, percent)
        self._sent = False
        try:
            return run_abandonable(
                self.address, self.timeout,
                lambda: asyncio.run(self._write_guarded(frame, authorize)))
        except DriverError:
            if self._sent:
                return False
            raise

    async def _write_guarded(self, frame, authorize=None):
        import asyncio
        try:
            return await asyncio.wait_for(self._write_frame(frame, authorize),
                                          timeout=self.timeout)
        except asyncio.TimeoutError:
            raise DriverError(
                "%s did not finish within %g seconds, so the write was "
                "given up" % (self.address, self.timeout))

    async def _write_frame(self, frame, authorize=None):
        import asyncio
        buffer = bytearray()
        arrived = asyncio.Event()
        echoed = False

        def on_notify(_sender, data):
            buffer.extend(bytes(data))
            arrived.set()

        try:
            async with connected(self._client()) as client:
                await client.start_notify(IO_UUID, on_notify)
                if authorize is not None and not authorize():
                    raise DriverError(
                        "the request was withdrawn while the link came up, "
                        "so nothing was sent")
                # While the write is in flight the frame may reach the
                # device, so a deadline or an abandoned thread from here on
                # counts it as sent. A write the transport refuses with an
                # error is taken as not sent, although a link that drops after
                # the frame arrived and before its response looks the same.
                # The request then stays for a later poll rather than
                # holding the next write off for twenty hours. Sending it
                # again is safe: the frame sets an absolute count, and the
                # next poll refuses a request the shunt already reads as
                # met.
                self._sent = True
                try:
                    await client.write_gatt_char(IO_UUID, frame,
                                                 response=True)
                except Exception as exc:
                    self._sent = False
                    raise DriverError("the write to %s was refused, so "
                                      "nothing was sent: %s"
                                      % (self.address, exc))
                try:
                    gaps = 0
                    while (bytes(frame) not in bytes(buffer)
                           and gaps < REPLY_GAPS):
                        arrived.clear()
                        try:
                            await asyncio.wait_for(arrived.wait(),
                                                   timeout=self.settle)
                            gaps = 0
                        except asyncio.TimeoutError:
                            gaps += 1
                    echoed = bytes(frame) in bytes(buffer)
                    await client.stop_notify(IO_UUID)
                except Exception:
                    pass
        except DriverError:
            if not self._sent:
                raise
        except Exception as exc:
            if not self._sent:
                raise DriverError("cannot write to %s: %s" % (self.address, exc))
        return echoed

    async def _guarded(self, commands):
        """Run the exchange under one hard deadline.

        Scanning, connecting, writing and waiting are all inside it. Without
        this, a radio that accepts a connection and then stops answering
        leaves the collector running forever. That is survivable under
        telegraf, which kills the process, but the installer runs a check
        with telegraf stopped and no timeout of its own, so a stall there
        leaves the whole node silent until somebody drives out to it.
        """
        import asyncio
        try:
            return await asyncio.wait_for(self._exchange(commands),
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
                "the qinglan driver needs bleak (apt install python3-bleak)")
        return BleakClient(self.address, timeout=self.timeout)

    async def _exchange(self, commands):
        import asyncio

        messages = {}
        unanswered = []
        arrived = asyncio.Event()
        buffer = bytearray()

        def on_notify(_sender, data):
            # A reply longer than the negotiated packet size arrives in
            # pieces, with no terminator to mark the end. The sizes are fixed
            # and known, so the reader gathers until it holds a whole record.
            buffer.extend(bytes(data))
            if len(buffer) > MAX_BUFFER_BYTES:
                self.overflowed += 1
                del buffer[:-MAX_BUFFER_BYTES]
            self.peak_buffer = max(self.peak_buffer, len(buffer))
            arrived.set()

        try:
            async with connected(self._client()) as client:
                await client.start_notify(IO_UUID, on_notify)
                for command in commands:
                    await client.write_gatt_char(
                        IO_UUID, request(command, self.device_address),
                        response=True)
                    frame = await self._reply(command, buffer, arrived)
                    reason = (frame_is_valid(frame, command,
                                             self.device_address)
                              if frame else "no reply")
                    if reason:
                        sys.stderr.write("%s: no usable reply to %#04x: %s\n"
                                         % (self.address, command, reason))
                        unanswered.append(command)
                        continue
                    messages[command] = frame
                await client.stop_notify(IO_UUID)
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError("cannot read %s: %s" % (self.address, exc))

        if self.overflowed:
            sys.stderr.write(
                "%s: discarded unrecognised traffic %d time(s)\n"
                % (self.address, self.overflowed))

        if not messages:
            raise DriverError(
                "%s connected but answered nothing at bus address %d. Another "
                "device may hold the one connection it allows, or the bus "
                "address may be wrong" % (self.address, self.device_address))

        if unanswered:
            # Published as a field rather than only logged, so that a shunt
            # answering some commands and not others is visible on a dashboard
            # instead of looking healthy with fields quietly absent.
            messages[UNANSWERED] = unanswered

        return messages

    async def _reply(self, command, buffer, arrived):
        """Gather one whole record, or give up on this command.

        Waiting for a quiet gap instead was wrong twice over. A device that
        takes longer than the gap to begin answering was abandoned while its
        reply was still coming, and that reply then arrived inside the next
        command's window and spoiled a record that would otherwise have been
        good. Reading to a known length removes both, because every reply
        here is a fixed size and starts with the command it answers.
        """
        import asyncio
        quiet_gaps = 0
        while True:
            frame = take_frame(buffer, command, self.device_address)
            if frame is not None:
                return frame
            if quiet_gaps >= REPLY_GAPS:
                return None
            arrived.clear()
            try:
                await asyncio.wait_for(arrived.wait(), timeout=self.settle)
                # Something arrived, so the device is still answering. Keep
                # gathering however many pieces the record takes.
                quiet_gaps = 0
            except asyncio.TimeoutError:
                quiet_gaps += 1

    def close(self):
        """Nothing to release: the connection closes with its context."""

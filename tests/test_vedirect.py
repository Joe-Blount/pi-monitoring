import io
import json
import os
import time

import inspect

import pytest

from monitoring.drivers import vedirect
from monitoring.drivers.base import DriverError
from tests import vedirect_fixtures as fx


def parse(data):
    """Run the frame parser over a fixed block of bytes."""
    return list(vedirect.frames(io.BytesIO(data), stop_when_empty=True))


def test_a_good_frame_parses_and_validates():
    (fields, ok), = parse(fx.frame(fx.SUNNY))
    assert ok
    assert fields["V"] == "13510" and fields["PPV"] == "300"


def test_a_corrupt_frame_is_reported_not_hidden():
    (fields, ok), = parse(fx.corrupt(fx.frame(fx.SUNNY)))
    assert not ok
    assert fields["V"] == "13510"


@pytest.mark.parametrize("byte,name", [(0x0D, "carriage return"),
                                       (0x0A, "line feed"),
                                       (0x09, "tab")])
def test_a_checksum_byte_that_is_a_separator_does_not_split_the_frame(byte, name):
    """The case that breaks line-based parsing.

    The checksum is a single raw byte and may itself be a separator. Reading
    by lines splits such a frame in two, which happens about once every 85
    frames: often enough to look like flaky hardware, rare enough to survive
    a casual test.
    """
    data = fx.frame_with_checksum_byte(fx.SUNNY, byte)
    assert data[-1] == byte
    results = parse(data)
    assert len(results) == 1, "%s checksum split the frame" % name
    fields, ok = results[0]
    assert ok and fields["V"] == "13510"


def test_several_frames_in_one_stream_are_separated():
    data = fx.frame(fx.SUNNY) + fx.frame(fx.NIGHT) + fx.frame(fx.SUNNY)
    results = parse(data)
    assert len(results) == 3
    assert all(ok for _, ok in results)
    assert results[1][0]["PPV"] == "0"


def test_a_corrupt_frame_does_not_disturb_the_next_one():
    data = fx.corrupt(fx.frame(fx.SUNNY)) + fx.frame(fx.NIGHT)
    results = parse(data)
    assert len(results) == 2
    assert results[0][1] is False
    assert results[1][1] is True


def test_attaching_mid_stream_costs_one_frame_then_resynchronises():
    """A reader that starts listening partway through a frame cannot validate
    that frame, because the bytes it missed are part of the checksum. It must
    report that one as bad and recover, rather than mis-parse or give up."""
    data = b"garbage\r\nmid\tframe" + fx.frame(fx.SUNNY) + fx.frame(fx.NIGHT)
    results = parse(data)
    assert results[0][1] is False, "a frame joined midway cannot be valid"
    assert results[-1][1] is True, "the parser must recover on the next frame"


# -- unit conversion ---------------------------------------------------------

def test_millivolts_and_milliamps_are_scaled():
    values = vedirect.normalize(dict(fx.SUNNY))
    assert values["battery_volts"] == 13.51
    assert values["battery_amps"] == 21.8
    assert values["pv_volts"] == 33.7


def test_battery_watts_is_derived():
    values = vedirect.normalize(dict(fx.SUNNY))
    assert values["battery_watts"] == round(13.51 * 21.8, 1)


def test_panel_amps_is_derived_because_the_controller_never_reports_it():
    values = vedirect.normalize(dict(fx.SUNNY))
    assert values["pv_amps"] == round(300 / 33.7, 2)


def test_panel_amps_at_night_is_zero_not_a_division_by_zero():
    """At night the array sits at zero volts, and InfluxDB cannot store the
    result of dividing by it."""
    values = vedirect.normalize(dict(fx.NIGHT))
    assert values["pv_amps"] == 0.0


def test_charge_state_and_tracker_become_readable_strings():
    assert vedirect.normalize(dict(fx.SUNNY))["charge_state"] == "bulk"
    assert vedirect.normalize(dict(fx.SUNNY))["tracker"] == "mppt_active"
    assert vedirect.normalize(dict(fx.NIGHT))["charge_state"] == "off"


def test_an_unknown_charge_state_is_passed_through_not_dropped():
    values = vedirect.normalize(dict(fx.SUNNY, CS="99"))
    assert values["charge_state"] == "cs_99"


def test_off_reason_keeps_both_the_hex_and_the_number():
    values = vedirect.normalize(dict(fx.NIGHT))
    assert values["off_reason"] == "0x00000001"
    assert values["off_reason_code"] == 1


def test_yields_are_scaled_to_kilowatt_hours():
    values = vedirect.normalize(dict(fx.SUNNY))
    assert values["yield_total_kwh"] == 90.55
    assert values["yield_today_kwh"] == 1.71


def test_a_missing_field_is_none_rather_than_an_error():
    sparse = {"V": "13000"}
    values = vedirect.normalize(sparse)
    assert values["battery_volts"] == 13.0
    assert values["pv_watts"] is None
    assert "pv_amps" not in values


def test_a_nonsense_value_does_not_cost_the_whole_frame():
    values = vedirect.normalize(dict(fx.SUNNY, PPV="---"))
    assert values["pv_watts"] is None
    assert values["battery_volts"] == 13.51


def test_identity_fields_are_available_for_bring_up():
    assert vedirect.identity(dict(fx.SUNNY)) == {
        "PID": "0xA057", "FW": "159", "SER#": "HQ25453MGTX"}


# -- the whole path, reading to line protocol --------------------------------



# -- the production paths: a port that is there but says nothing -------------

class SilentPort:
    """A serial port that is open and returns a timeout on every read.

    What a connected cable with a dark controller looks like, or a by-id path
    that resolved to a different adapter.
    """

    def __init__(self):
        self.reads = 0

    def read(self, _n):
        self.reads += 1
        return b""

    def close(self):
        pass


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 0.5
        return self.now


def test_a_silent_port_gives_up_rather_than_waiting_forever():
    """Without a limit this blocks indefinitely: a check that never returns,
    an install script that stops with no message, and a long-lived child that
    emits nothing and never exits, so nothing restarts it."""
    with pytest.raises(DriverError) as exc:
        list(vedirect.frames(SilentPort(), idle_limit=5, clock=FakeClock()))
    message = str(exc.value)
    assert "no complete frame" in message
    assert "controller may be off" in message and "port" in message


def test_the_driver_read_gives_up_on_a_silent_port():
    driver = vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                              "frame_timeout": 1}, {})
    driver._serial = SilentPort()
    with pytest.raises(DriverError):
        driver.read()


def test_the_driver_check_gives_up_on_a_silent_port():
    driver = vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                              "frame_timeout": 1}, {})
    driver._serial = SilentPort()
    with pytest.raises(DriverError):
        driver.check()


class NoisePort:
    """A stream that is not VE.Direct: the wrong baud rate, or a bad line."""

    def __init__(self, total):
        self.left = total

    def read(self, _n):
        if self.left <= 0:
            return b""
        self.left -= 1
        # Tabs and newlines are what make the parser build fields; without a
        # Checksum label those fields would accumulate forever.
        return b"\t" if self.left % 3 == 0 else b"\n" if self.left % 5 == 0 else b"z"

    def close(self):
        pass


def test_garbage_does_not_accumulate_without_limit():
    """Noise is reported as bad frames of bounded size. Kept whole, 200 KB
    of it would leave hundreds of fields holding over a hundred kilobytes,
    on a machine with a few hundred megabytes."""
    results = list(vedirect.frames(NoisePort(20000), stop_when_empty=True,
                                   max_frame_bytes=256))
    assert results, "noise must be reported as bad frames, not silently absorbed"
    assert all(ok is False for _, ok in results)
    # Each reported frame is bounded, so nothing grows without end.
    assert all(len(fields) < 200 for fields, _ in results)


def test_the_parser_recovers_after_abandoning_an_oversized_frame():
    """Recovery costs one frame, for the same reason attaching mid-stream
    does: the garbage before the abandon is counted into the checksum of
    whatever follows it. The frame after that is clean."""
    data = b"z" * 2000 + fx.frame(fx.SUNNY) + fx.frame(fx.NIGHT)
    results = list(vedirect.frames(io.BytesIO(data), stop_when_empty=True,
                                   max_frame_bytes=256))
    assert results[-1][1] is True, "the parser must recover, not stay broken"


# -- stream thinning ---------------------------------------------------------

class ReplayPort:
    def __init__(self, data):
        self.data = io.BytesIO(data)
        self.sent = []

    def write(self, data):
        self.sent.append(data)

    def read(self, n):
        return self.data.read(n)

    def close(self):
        pass


def drain(driver):
    """Collect what a stream emits before the port falls silent."""
    out = []
    try:
        for reading in driver.stream():
            out.append(reading)
    except DriverError:
        pass            # the finite test port runs out, which is the giving-up path
    return out


def streaming_driver(frames_of_data, emit_every="30s"):
    driver = vedirect.VedirectDriver(
        "mppt", {"port": "/dev/fake", "emit_every": emit_every,
                 "frame_timeout": STREAM_BUDGET}, {})
    driver._serial = ReplayPort(frames_of_data)
    return driver


def test_streaming_publishes_at_the_asked_rate_not_once_per_frame(monkeypatch):
    """Frames arrive about once a second. Publishing all of them would store
    thirty times the data for no extra information."""
    monkeypatch.setattr(vedirect.time, "monotonic", lambda: 1000.0)
    emitted = drain(streaming_driver(fx.frame(fx.SUNNY) * 10))
    assert len(emitted) == 1, "ten frames in one window must publish once"


def test_streaming_emits_again_once_the_window_has_passed(monkeypatch):
    clock = [1000.0]

    def advancing():
        clock[0] += 20.0
        return clock[0]

    monkeypatch.setattr(vedirect.time, "monotonic", advancing)
    emitted = drain(streaming_driver(fx.frame(fx.SUNNY) * 10))
    # Exactly: the clock advances 20s per call against a 30s window, so every
    # other frame publishes. "more than one" would hide an off-by-one.
    assert len(emitted) == 5


def test_a_wall_clock_set_backward_does_not_silence_the_stream(monkeypatch):
    """The window is measured on the monotonic clock, so a wall clock that
    steps back an hour mid stream changes nothing."""
    wall = [5000.0]
    steady = [1000.0]

    def stepping_back():
        wall[0] -= 3600.0
        return wall[0]

    def advancing():
        steady[0] += 20.0
        return steady[0]

    monkeypatch.setattr(vedirect.time, "time", stepping_back)
    monkeypatch.setattr(vedirect.time, "monotonic", advancing)
    emitted = drain(streaming_driver(fx.frame(fx.SUNNY) * 10))
    assert len(emitted) == 5


# -- the driver's own production paths ---------------------------------------

#: Generous on purpose, for tests that parse a frame and return. The parser
#: checks this budget on every byte against the wall clock, so a small value
#: makes a test that borrows the helper fail on a loaded machine for a reason
#: that has nothing to do with what it asserts. Nothing waits this out: a
#: frame is already in the port when these start.
UNBOUNDED = 30.0

#: What the streaming helper gets instead, because there the budget is the
#: termination condition rather than a safety net: the port never runs dry,
#: so the stream ends when this expires. Short enough to keep the suite quick,
#: and far enough above the work involved that load does not end it early.
STREAM_BUDGET = 0.5


def frame_source(data):
    driver = vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                              "frame_timeout": UNBOUNDED}, {})
    driver._serial = ReplayPort(data)
    return driver


def test_read_returns_the_first_good_frame():
    """The method telegraf actually calls. Only the parser underneath it had
    a test."""
    values = frame_source(fx.frame(fx.SUNNY)).read()
    assert values["battery_volts"] == 13.51
    assert values["charge_state"] == "bulk"


def test_read_skips_a_corrupt_frame_and_uses_the_next():
    """A noisy line is normal; the controller simply sends another."""
    values = frame_source(fx.corrupt(fx.frame(fx.SUNNY)) + fx.frame(fx.NIGHT)).read()
    assert values["pv_watts"] == 0.0


def test_read_gives_up_on_a_line_that_talks_but_never_says_anything_valid():
    """A port that runs dry stops through the idle limit, which is a different
    path: the frame deadline this names was never reached at all."""
    driver = vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                              "frame_timeout": 0.2}, {})
    driver._serial = EndlessCorruptPort()
    with pytest.raises(DriverError) as exc:
        driver.read()
    assert "failed the checksum" in str(exc.value)


def test_check_reports_the_controller_identity():
    """What the install script prints while someone is standing at the
    machine, so it has to name the device rather than just say yes."""
    detail = frame_source(fx.frame(fx.SUNNY)).check()
    assert "HQ25453MGTX" in detail and "0xA057" in detail


class EndlessCorruptPort:
    """A line that keeps talking and never says anything valid.

    Distinct from a silent port: here bytes do arrive, so the idle limit never
    fires and the frame deadline is what has to stop it.
    """

    def __init__(self):
        self.data = fx.corrupt(fx.frame(fx.SUNNY))
        self.at = 0

    def read(self, n):
        out = self.data[self.at:self.at + n]
        self.at = (self.at + n) % len(self.data)
        return out

    def close(self):
        pass


def test_check_fails_clearly_when_a_talkative_line_says_nothing_valid():
    driver = vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                              "frame_timeout": 0.2}, {})
    driver._serial = EndlessCorruptPort()
    with pytest.raises(DriverError) as exc:
        driver.check()
    assert "none valid" in str(exc.value)
    assert "nothing else holds the port" in str(exc.value)


def test_raw_returns_the_unparsed_fields_for_bringing_up_a_cable():
    out = frame_source(fx.frame(fx.SUNNY)).raw()
    assert out["checksum_ok"] is True
    assert out["fields"]["V"] == "13510"


def test_a_long_run_of_corrupt_frames_ends_the_stream():
    """A persistently bad line must exit so telegraf restarts the child,
    rather than streaming silence forever."""
    driver = frame_source(fx.corrupt(fx.frame(fx.SUNNY)) * 120)
    with pytest.raises(DriverError) as exc:
        list(driver.stream())
    assert "consecutive frames failed" in str(exc.value)


def test_an_off_reason_that_is_not_hex_does_not_lose_the_frame():
    values = vedirect.normalize(dict(fx.SUNNY, OR="unexpected"))
    assert values["off_reason"] == "unexpected"
    assert "off_reason_code" not in values
    assert values["battery_volts"] == 13.51


# -- a line that trickles without ever finishing a frame -------------------

class TricklingPort:
    """Bytes that never complete a frame, arriving for ever.

    This is the shape that defeats an idle limit. Every byte resets the
    silence timer, so the line is never idle, and nothing is ever yielded,
    so a caller checking its own deadline between frames never gets a turn.
    """

    def __init__(self, _clock=None):
        self.reads = 0

    def read(self, _count):
        self.reads += 1
        return b"x"


def test_a_trickling_line_is_stopped_even_though_it_is_never_idle():
    clock = FakeClock()
    port = TricklingPort(clock)
    with pytest.raises(DriverError) as raised:
        for _ in vedirect.frames(port, idle_limit=10, clock=clock,
                                 total_limit=10):
            pass
    assert "no complete frame" in str(raised.value)
    # Stopped near its limit rather than running away. The clock advances
    # every time the reader consults it, so simulated time climbs with work
    # done rather than at a fixed rate; the bound is what matters, not the
    # exact figure.
    assert clock.now < 30, "ran for %.0f simulated seconds" % clock.now


def test_the_bounded_callers_pass_a_total_limit_and_the_stream_does_not():
    source = inspect.getsource(vedirect)
    stream = source[source.index("def stream("):source.index("def check(")]
    assert "total_limit" not in stream, (
        "a resident stream must not stop itself")
    for method in ("def read(", "def check(", "def raw("):
        start = source.index(method)
        body = source[start:start + 900]
        assert "total_limit" in body, method


# -- charger settings over HEX -----------------------------------------------

hexp = vedirect


def reply(register, value, size, flags=0):
    return vedirect.hex_frame(
        hexp.GET, register.to_bytes(2, "little") + bytes([flags])
        + value.to_bytes(size, "little"))


def test_a_hex_reply_between_frames_does_not_spoil_the_text_frames():
    heard = []
    data = (fx.frame(fx.SUNNY) + reply(hexp.ABSORPTION_TIME_LIMIT, 800, 2)
            + fx.frame(fx.SUNNY))
    results = list(vedirect.frames(io.BytesIO(data), stop_when_empty=True,
                                   on_hex=heard.append))
    assert [ok for _, ok in results] == [True, True]
    assert len(heard) == 1


def test_settings_are_published_scaled_with_the_reading(monkeypatch):
    monkeypatch.setattr(vedirect.time, "monotonic", lambda: 1000.0)
    data = (fx.frame(fx.SUNNY)
            + reply(hexp.ABSORPTION_TIME_LIMIT, 800, 2)
            + reply(hexp.ABSORPTION_VOLTAGE, 1420, 2)
            + reply(0xEDF2, (-1620) % 65536, 2)
            + reply(hexp.BATTERY_TYPE, 255, 1)
            + fx.frame(fx.SUNNY))
    driver = streaming_driver(data, emit_every="0s")
    emitted = drain(driver)
    last = emitted[-1]
    assert last["cfg_absorption_time_h"] == 8.0
    assert last["cfg_absorption_voltage_v"] == 14.2
    assert last["cfg_temp_compensation_mv_k"] == -16.2
    assert last["cfg_battery_type"] == 255.0


def test_a_reply_with_an_error_flag_or_wrong_size_is_ignored():
    driver = streaming_driver(b"")
    driver._heard(vedirect.hex_frame(hexp.GET, bytes([0xFB, 0xED, 0x01])))
    driver._heard(reply(hexp.ABSORPTION_TIME_LIMIT, 8, 1))
    driver._heard(b":garbage")
    assert driver._settings == {}


def test_without_a_request_file_only_gets_are_written(monkeypatch):
    clock = [1000.0]

    def advancing():
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(vedirect.time, "monotonic", advancing)
    driver = streaming_driver(fx.frame(fx.SUNNY) * 30)
    drain(driver)
    sent = driver._serial.sent
    assert len(sent) == len(vedirect.SETTINGS)
    for frame_bytes in sent:
        command, _ = vedirect.hex_parse(frame_bytes)
        assert command == hexp.GET


def test_asking_for_settings_can_be_turned_off():
    driver = vedirect.VedirectDriver(
        "mppt", {"port": "/dev/fake", "settings_every": 0}, {})
    driver._serial = ReplayPort(fx.frame(fx.SUNNY) * 3)
    drain(driver)
    assert driver._serial.sent == []


def test_a_get_names_the_register_little_endian_with_zero_flags():
    sent = vedirect.hex_get(vedirect.ABSORPTION_TIME_LIMIT)
    assert sent == b":7FBED00" + b"%02X\n" % ((0x55 - 7 - 0xFB - 0xED) & 0xFF)
    assert vedirect.hex_parse(sent) == (vedirect.GET, bytes([0xFB, 0xED, 0x00]))


def test_a_ping_has_the_check_the_protocol_document_gives():
    assert vedirect.hex_ping() == b":154\n"


@pytest.mark.parametrize("line", [
    b"", b"7FBED00", b":", b":7FBED0070",
    b":7fbed0070\n", b":7FBED00G0\n", b":7FBED0071\n"])
def test_a_damaged_hex_frame_is_refused(line):
    with pytest.raises(vedirect.HexError):
        vedirect.hex_parse(line)


# -- the write channel: the one Set ------------------------------------------

def test_a_set_names_the_absorption_time_little_endian_with_zero_flags():
    sent = vedirect.hex_set_absorption_time(800)
    check = (0x55 - 8 - 0xFB - 0xED - 0x00 - 0x20 - 0x03) & 0xFF
    assert sent == b":8FBED002003%02X\n" % check
    assert vedirect.hex_parse(sent) == (
        vedirect.SET, bytes([0xFB, 0xED, 0x00, 0x20, 0x03]))


@pytest.mark.parametrize("value", [99, 1001, 0, -100, 65535, True, 800.0,
                                   "800", None])
def test_the_set_builder_refuses_anything_outside_one_to_ten_hours(value):
    with pytest.raises(vedirect.HexError):
        vedirect.hex_set_absorption_time(value)


@pytest.mark.parametrize("value", [100, 1000])
def test_the_set_builder_takes_one_and_ten_hours(value):
    command, payload = vedirect.hex_parse(
        vedirect.hex_set_absorption_time(value))
    assert command == vedirect.SET
    assert int.from_bytes(payload[3:], "little") == value


def _enclosing_functions(tree):
    """Each call in `tree`, with the name of the function it is inside."""
    import ast
    out = []

    def walk(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, child.name)
                continue
            if isinstance(child, ast.Call):
                out.append((child, owner))
            walk(child, owner)

    walk(tree, None)
    return out


def test_only_one_set_can_be_built_and_only_gets_and_it_are_written():
    """Read from the module's source, so a second Set added anywhere, or a
    write of anything but these two builders, fails here before it can be
    sent."""
    import ast
    tree = ast.parse(inspect.getsource(vedirect))
    built = set()
    written = set()
    for call, owner in _enclosing_functions(tree):
        target = call.func
        if isinstance(target, ast.Name) and target.id == "hex_frame":
            command = call.args[0]
            assert isinstance(command, ast.Name), owner
            built.add((owner, command.id))
        if isinstance(target, ast.Attribute) and target.attr == "write" and (
                isinstance(target.value, ast.Attribute)
                and target.value.attr == "_serial"):
            argument = call.args[0]
            if isinstance(argument, ast.Name):
                written.add((owner, "frame"))
                continue
            assert isinstance(argument, ast.Call), owner
            written.add((owner, argument.func.id))
    assert built == {("hex_get", "GET"), ("hex_ping", "PING"),
                     ("hex_set_absorption_time", "SET")}
    assert written == {("_ask", "hex_get"), ("_send", "frame")}
    send = inspect.getsource(vedirect.VedirectDriver._send)
    assert 'frame = hex_set_absorption_time(flight["hundredths"])' in send
    assert [name for name in dir(vedirect) if name.startswith("hex_set")] == [
        "hex_set_absorption_time", "hex_set_reply"]


# -- the write channel: the request, the rules and the outcome ---------------

class Clock:
    """The monotonic clock and the boot it counts in."""

    def __init__(self, now=1000.0, boot="boot-a"):
        self.now = now
        self.boot = boot


@pytest.fixture
def clock(monkeypatch):
    held = Clock()
    monkeypatch.setattr(vedirect.time, "monotonic", lambda: held.now)
    monkeypatch.setattr(vedirect, "monotonic", lambda: held.now)
    monkeypatch.setattr(vedirect, "boot_id", lambda: held.boot)
    return held


class Charger:
    """The charger at the far end of the cable.

    It sends a text frame every `step` seconds of the test's clock and, in a
    gap between frames, the HEX replies to what was written to it. A reply
    comes in the next gap, or that many frames later for a delay. Its
    registers answer Gets. A Set of the absorption time is echoed always and
    applied only while the battery type is user defined, as the real one
    does. `fine_from` is the frame from which frames come every half second,
    for a test that times the replies to a write. `reply_flags` and
    `reply_sizes` give a register's answers flags or another size.
    """

    def __init__(self, clock, frames=200, step=5.0, battery=255,
                 absorption=200, answers=True, echo=True, echo_flags=0,
                 echo_value=None, takes=True, on_frame=None, fine_from=None,
                 get_delay=0, echo_delay=0, readback_delay=0, on_write=None,
                 reply_flags=None, reply_sizes=None):
        self.clock = clock
        self.left = frames
        self.step = step
        self.fine_from = fine_from
        self.frame_index = 0
        self.registers = {reg: 0 for _, reg, _, _, _ in vedirect.SETTINGS}
        self.sizes = {reg: size for _, reg, size, _, _ in vedirect.SETTINGS}
        self.registers[vedirect.BATTERY_TYPE] = battery
        self.registers[vedirect.ABSORPTION_TIME_LIMIT] = absorption
        self.answers = answers
        self.echo = echo
        self.echo_flags = echo_flags
        self.echo_value = echo_value
        self.takes = takes
        self.on_frame = on_frame
        self.on_write = on_write
        self.get_delay = get_delay
        self.echo_delay = echo_delay
        self.readback_delay = readback_delay
        self.reply_flags = reply_flags or {}
        self.reply_sizes = reply_sizes or {}
        self.after_set = False
        self.buffer = bytearray()
        self.replies = []
        self.sent = []
        self.log = []
        self.sets = []

    def read(self, n):
        if not self.buffer:
            due = [data for at, data in self.replies if at <= self.frame_index]
            if due:
                self.replies = [(at, data) for at, data in self.replies
                                if at > self.frame_index]
                self.buffer += b"".join(due)
            elif self.left > 0:
                self.left -= 1
                self.frame_index += 1
                fine = (self.fine_from is not None
                        and self.frame_index > self.fine_from)
                self.clock.now += 0.5 if fine else self.step
                if self.on_frame is not None:
                    self.on_frame(self.frame_index, self.clock.now)
                self.buffer += fx.frame(fx.SUNNY)
            else:
                # Ends the stream at once, where a silent port would wait out
                # the idle limit.
                raise DriverError("the test's charger has sent every frame")
        out = bytes(self.buffer[:n])
        del self.buffer[:n]
        return out

    def write(self, data):
        self.sent.append(bytes(data))
        self.log.append((self.clock.now, bytes(data)))
        if self.on_write is not None:
            self.on_write(self, bytes(data))
        command, payload = vedirect.hex_parse(data)
        register = int.from_bytes(payload[0:2], "little")
        if command == vedirect.GET and self.answers:
            delay = self.get_delay
            if self.after_set and register == vedirect.ABSORPTION_TIME_LIMIT:
                delay, self.after_set = self.readback_delay, False
            self.replies.append((self.frame_index + delay, reply(
                register, self.registers[register],
                self.reply_sizes.get(register, self.sizes[register]),
                self.reply_flags.get(register, 0))))
        elif command == vedirect.SET:
            value = int.from_bytes(payload[3:], "little")
            self.sets.append((self.clock.now, value))
            self.after_set = True
            if self.takes and self.registers[vedirect.BATTERY_TYPE] == 255:
                self.registers[register] = value
            if self.echo:
                echoed = value if self.echo_value is None else self.echo_value
                self.replies.append((self.frame_index + self.echo_delay,
                                     vedirect.hex_frame(
                                         vedirect.SET, payload[0:2]
                                         + bytes([self.echo_flags])
                                         + echoed.to_bytes(2, "little"))))

    def close(self):
        pass


def writing_driver(tmp_path, charger, **params):
    driver = vedirect.VedirectDriver("mppt", dict({
        "port": "/dev/fake", "emit_every": "0s",
        "frame_timeout": STREAM_BUDGET,
        "request_file": str(tmp_path / "request.json"),
        "record_file": str(tmp_path / "record.json")}, **params), {})
    driver._serial = charger
    return driver


#: Given for a key in ask(), leaves the key out of the request.
DROP = object()


def ask(tmp_path, hours=8.0, request_id=1, **extra):
    """Leave a request, stamped with the boot and the monotonic clock as the
    controller stamps it. `extra` adds keys or replaces the stamps."""
    body = dict({"id": request_id, "absorption_time_hours": hours,
                 "boot_id": vedirect.boot_id(),
                 "monotonic": vedirect.monotonic()}, **extra)
    body = {key: value for key, value in body.items() if value is not DROP}
    temporary = tmp_path / "request.json.tmp"
    temporary.write_text(json.dumps(body))
    os.replace(temporary, tmp_path / "request.json")


def record(tmp_path):
    return json.loads((tmp_path / "record.json").read_text())


def kept(request_id, result, handled="same"):
    """The record expected after an outcome."""
    return {"handled": request_id if handled == "same" else handled,
            "id": request_id, "result": result}


def last_write(readings):
    return {key: readings[-1].get(key) for key in vedirect.WRITE_FIELDS}


GET_BATTERY = vedirect.hex_get(vedirect.BATTERY_TYPE)
GET_ABSORPTION = vedirect.hex_get(vedirect.ABSORPTION_TIME_LIMIT)


def test_a_request_is_set_echoed_read_back_and_published(tmp_path, clock):
    start = clock.now
    ask(tmp_path, 8.0)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert [value for _, value in charger.sets] == [800]
    at, _ = charger.sets[0]
    assert at - start >= vedirect.MIN_WRITE_GAP_SECONDS
    # The battery type and the absorption time are asked for just before
    # the Set, and the readback is the next frame written after it.
    index = charger.sent.index(vedirect.hex_set_absorption_time(800))
    assert charger.sent[index - 2:index] == [GET_BATTERY, GET_ABSORPTION]
    assert charger.sent[index + 1] == GET_ABSORPTION
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_OK}
    assert readings[-1]["cfg_absorption_time_h"] == 8.0
    assert record(tmp_path) == kept(1, vedirect.WRITE_OK)


def test_no_set_is_sent_in_the_first_ten_minutes_of_a_stream(tmp_path, clock):
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=110, step=5.0)     # 550 s
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert last_write(readings) == {"cfg_write_id": None,
                                    "cfg_write_result": None}


def test_two_sets_are_ten_minutes_apart_whatever_the_file_asks(tmp_path,
                                                               clock):
    def keep_asking(index, now):
        # A request with a higher id every ten seconds, alternating between
        # two values.
        if index % 2 == 0:
            request_id = index // 2
            ask(tmp_path, 8.0 if request_id % 2 else 2.0, request_id)

    charger = Charger(clock, frames=800, step=5.0, on_frame=keep_asking)
    drain(writing_driver(tmp_path, charger))
    times = [at for at, _ in charger.sets]
    assert len(times) >= 3
    assert all(later - earlier >= vedirect.MIN_WRITE_GAP_SECONDS
               for earlier, later in zip(times, times[1:]))


def test_a_request_waiting_on_the_gap_is_sent_once_it_has_passed(tmp_path,
                                                                 clock):
    def second(index, now):
        if index == 140:                  # 700 s, after the first write
            ask(tmp_path, 6.0, 2)

    ask(tmp_path, 8.0, 1)
    charger = Charger(clock, frames=400, step=5.0, on_frame=second)
    readings = drain(writing_driver(tmp_path, charger))
    (first, _), (then, value) = charger.sets
    assert value == 600
    assert then - first >= vedirect.MIN_WRITE_GAP_SECONDS
    assert last_write(readings) == {"cfg_write_id": 2.0,
                                    "cfg_write_result": vedirect.WRITE_OK}


@pytest.mark.parametrize("hours", [0.99, 10.01, 0, -3, 1e300, "8", True,
                                   None, [8], {"h": 8}, float("nan"),
                                   float("inf"), 10 ** 400])
def test_an_absorption_time_outside_one_to_ten_hours_is_refused(tmp_path,
                                                                clock, hours):
    ask(tmp_path, hours)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_REFUSED}
    assert record(tmp_path) == kept(1, vedirect.WRITE_REFUSED, handled=None)


@pytest.mark.parametrize("hours,hundredths", [(1.0, 100), (10.0, 1000),
                                              (1, 100), (7.5, 750)])
def test_the_limits_of_the_range_are_written(tmp_path, clock, hours,
                                             hundredths):
    ask(tmp_path, hours)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert [value for _, value in charger.sets] == [hundredths]
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_OK


@pytest.mark.parametrize("extra", [{"register": 0xEDF1},
                                   {"battery_type": 8},
                                   {"float_voltage_v": 13.5}])
def test_a_request_that_names_anything_else_is_refused(tmp_path, clock,
                                                       extra):
    ask(tmp_path, 8.0, **extra)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_REFUSED


@pytest.mark.parametrize("body", [
    {"absorption_time_hours": 8.0}, {"id": "1", "absorption_time_hours": 8.0},
    {"id": 1.0, "absorption_time_hours": 8.0},
    {"id": True, "absorption_time_hours": 8.0},
    {"id": -1, "absorption_time_hours": 8.0},
    {"id": 2 ** 60, "absorption_time_hours": 8.0}])
def test_a_request_without_a_usable_id_is_refused_and_uses_up_no_id(
        tmp_path, clock, body):
    def then_a_good_one(index, now):
        if index == 20:
            ask(tmp_path, 8.0, 1)

    (tmp_path / "request.json").write_text(json.dumps(body))
    charger = Charger(clock, on_frame=then_a_good_one)
    readings = drain(writing_driver(tmp_path, charger))
    assert last_write(readings[:10]) == {
        "cfg_write_id": float(vedirect.NO_REQUEST_ID),
        "cfg_write_result": vedirect.WRITE_REFUSED}
    assert [value for _, value in charger.sets] == [800]
    assert record(tmp_path) == kept(1, vedirect.WRITE_OK)


def test_a_refused_request_does_not_use_up_its_id(tmp_path, clock):
    def corrected(index, now):
        if index == 20:
            ask(tmp_path, 8.0, 5)

    ask(tmp_path, 12.0, 5)
    charger = Charger(clock, on_frame=corrected)
    readings = drain(writing_driver(tmp_path, charger))
    assert last_write(readings[:10]) == {
        "cfg_write_id": 5.0, "cfg_write_result": vedirect.WRITE_REFUSED}
    assert [value for _, value in charger.sets] == [800]
    assert record(tmp_path) == kept(5, vedirect.WRITE_OK)


def test_a_preset_battery_type_is_skipped(tmp_path, clock):
    ask(tmp_path, 8.0)
    charger = Charger(clock, battery=8)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


@pytest.mark.parametrize("holds,sent", [(800, False), (799, False),
                                        (801, False), (798, True),
                                        (802, True), (200, True)])
def test_a_value_within_two_hundredths_of_the_setting_is_skipped(
        tmp_path, clock, holds, sent):
    ask(tmp_path, 8.0)
    charger = Charger(clock, absorption=holds)
    readings = drain(writing_driver(tmp_path, charger))
    assert bool(charger.sets) is sent
    assert readings[-1]["cfg_write_result"] == (
        vedirect.WRITE_OK if sent else vedirect.WRITE_SKIPPED)


def test_a_request_the_charger_holds_is_judged_on_a_fresh_reading(tmp_path,
                                                                  clock):
    ask(tmp_path, 2.0)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    due = [frame for at, frame in charger.log
           if at >= 1000.0 + vedirect.MIN_WRITE_GAP_SECONDS]
    assert due[:2] == [GET_BATTERY, GET_ABSORPTION]
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


def test_a_battery_type_that_turns_to_a_preset_is_read_before_the_set(
        tmp_path, clock):
    """The settings round read user defined; the charger was then put on a
    preset. The check just before the Set reads it again and skips."""
    def preset(index, now):
        if index == 30:
            charger.registers[vedirect.BATTERY_TYPE] = 8

    ask(tmp_path, 8.0)
    charger = Charger(clock, on_frame=preset)
    readings = drain(writing_driver(tmp_path, charger))
    assert readings[25]["cfg_battery_type"] == 255.0
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


def test_a_charger_that_stops_answering_is_not_written(tmp_path, clock):
    """The settings round was answered, and the charger then went quiet. A
    request is not judged on what the round read."""
    def quiet(index, now):
        if index == 30:
            charger.answers = False

    ask(tmp_path, 8.0)
    charger = Charger(clock, on_frame=quiet)
    readings = drain(writing_driver(tmp_path, charger))
    assert readings[25]["cfg_absorption_time_h"] == 2.0
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


def test_a_check_answered_after_the_limit_is_skipped(tmp_path, clock):
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=300, fine_from=110, get_delay=6)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


def test_settings_that_are_not_known_skip_the_request_after_the_gap(tmp_path,
                                                                    clock):
    ask(tmp_path, 8.0)
    charger = Charger(clock, answers=False)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


@pytest.mark.parametrize("charger_says", [
    {"echo": False}, {"echo_flags": vedirect.FLAG_PARAMETER_ERROR},
    {"echo_value": 700}, {"takes": False}])
def test_a_write_that_is_not_confirmed_is_failed_and_never_sent_again(
        tmp_path, clock, charger_says):
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=600, **charger_says)   # three gaps
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_FAILED}
    assert record(tmp_path) == kept(1, vedirect.WRITE_FAILED)


def test_a_readback_that_differs_publishes_what_the_charger_holds(tmp_path,
                                                                  clock):
    ask(tmp_path, 8.0)
    charger = Charger(clock, takes=False)
    readings = drain(writing_driver(tmp_path, charger))
    assert readings[-1]["cfg_absorption_time_h"] == 2.0


def test_the_stream_goes_on_while_a_write_waits_for_its_echo(tmp_path, clock):
    """Every frame is still published while the echo never comes."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=200, echo=False)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(readings) == 200


def test_no_get_goes_out_while_a_write_is_in_flight(tmp_path, clock):
    """The echo never comes, so nothing is written until the write has had
    its whole WRITE_REPLY_SECONDS, and then a fresh round of Gets starts."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=1400, step=0.5, echo=False)
    drain(writing_driver(tmp_path, charger))
    frames_only = [frame for _, frame in charger.log]
    at = frames_only.index(vedirect.hex_set_absorption_time(800))
    (sent_at, _), (next_at, following) = charger.log[at:at + 2]
    assert next_at - sent_at > vedirect.WRITE_REPLY_SECONDS
    assert following == vedirect.hex_get(vedirect.SETTINGS[0][1])


@pytest.mark.parametrize("echo", [True, False])
def test_every_setting_is_read_again_soon_after_a_write(tmp_path, clock,
                                                       echo):
    """The settings are read every half hour here, so the next round is not
    due until twenty minutes after the Set. Every setting is read again
    within a couple of minutes of the Set all the same, whether or not it
    was confirmed."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=200, echo=echo)
    drain(writing_driver(tmp_path, charger, settings_every="30m"))
    frames_only = [frame for _, frame in charger.log]
    at = frames_only.index(vedirect.hex_set_absorption_time(800))
    set_at = charger.log[at][0]
    registers = {int.from_bytes(vedirect.hex_parse(frame)[1][0:2], "little")
                 for when, frame in charger.log[at + 1:]
                 if when <= set_at + 120}
    assert registers == {reg for _, reg, _, _, _ in vedirect.SETTINGS}


def test_a_handled_request_is_not_handled_again_after_a_restart(tmp_path,
                                                                clock):
    ask(tmp_path, 8.0)
    drain(writing_driver(tmp_path, Charger(clock)))
    again = Charger(clock, absorption=200)
    readings = drain(writing_driver(tmp_path, again))
    assert again.sets == []
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_OK}


def test_a_failed_request_is_not_retried_after_a_restart(tmp_path, clock):
    ask(tmp_path, 8.0)
    drain(writing_driver(tmp_path, Charger(clock, echo=False)))
    again = Charger(clock)
    readings = drain(writing_driver(tmp_path, again))
    assert again.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_FAILED


def test_the_record_is_kept_before_the_set_goes_out(tmp_path, clock):
    """A driver that stops between the Set and its echo holds the id as
    handled, and failed, so it never sends it again."""
    seen = []

    class Watching(Charger):
        def write(self, data):
            if vedirect.hex_parse(data)[0] == vedirect.SET:
                seen.append(record(tmp_path))
            Charger.write(self, data)

    ask(tmp_path, 8.0)
    drain(writing_driver(tmp_path, Watching(clock)))
    assert seen == [kept(1, vedirect.WRITE_FAILED)]


def test_no_set_is_sent_when_the_record_cannot_be_kept(tmp_path, clock):
    ask(tmp_path, 8.0)
    charger = Charger(clock)
    driver = writing_driver(tmp_path, charger, record_file=str(
        tmp_path / "missing" / "record.json"))
    readings = drain(driver)
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_FAILED


@pytest.mark.parametrize("damaged", [
    "{", "[]", '{"handled": 1, "id": 1, "result": []}',
    '{"handled": 1, "id": 1, "result": {}}',
    '{"handled": 1, "id": 1, "result": "1"}',
    '{"id": 3, "result": 0.0}'])
def test_a_damaged_record_takes_the_waiting_request_as_handled(
        tmp_path, clock, damaged):
    """A record without "handled" is damaged too. Read as no id handled, it
    would have request 3, which it names as failed, sent again."""
    def later(index, now):
        if index == 150:
            ask(tmp_path, 6.0, 4)

    (tmp_path / "record.json").write_text(damaged)
    ask(tmp_path, 8.0, 3)
    charger = Charger(clock, frames=300, on_frame=later)
    readings = drain(writing_driver(tmp_path, charger))
    assert [value for _, value in charger.sets] == [600]
    assert last_write(readings) == {"cfg_write_id": 4.0,
                                    "cfg_write_result": vedirect.WRITE_OK}


@pytest.mark.parametrize("held", [5, 6])
def test_an_id_not_above_the_one_handled_is_ignored_and_said_once(
        tmp_path, clock, capsys, held):
    vedirect.write_record(str(tmp_path / "record.json"), held, held,
                          vedirect.WRITE_OK)
    ask(tmp_path, 8.0, 5)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_id"] == float(held)
    said = [line for line in capsys.readouterr().err.splitlines()
            if "only a higher id is taken" in line]
    assert len(said) == 1
    assert "'absorption_time_hours': 8.0" in said[0]


@pytest.mark.parametrize("text", ["", "{", "[1, 2]", "null", "8",
                                  "x" * 10000, "[" * 2000 + "]" * 2000,
                                  '{"id": 1, "absorption_time_hours": 8.0'])
def test_a_torn_or_damaged_request_file_costs_nothing(tmp_path, clock, text):
    (tmp_path / "request.json").write_text(text)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(readings) == 200
    assert charger.sets == []
    assert last_write(readings)["cfg_write_id"] is None


def test_no_request_file_costs_nothing(tmp_path, clock):
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(readings) == 200
    assert charger.sets == []


def test_a_request_withdrawn_before_its_set_is_not_sent(tmp_path, clock):
    def withdraw(index, now):
        if index == 60:
            os.remove(tmp_path / "request.json")

    ask(tmp_path, 8.0)
    charger = Charger(clock, on_frame=withdraw)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert last_write(readings)["cfg_write_id"] is None


def test_a_newer_request_replaces_one_still_waiting(tmp_path, clock):
    def replace(index, now):
        if index == 60:
            ask(tmp_path, 6.0, 2)

    ask(tmp_path, 8.0, 1)
    charger = Charger(clock, on_frame=replace)
    readings = drain(writing_driver(tmp_path, charger))
    assert [value for _, value in charger.sets] == [600]
    assert readings[-1]["cfg_write_id"] == 2.0


def test_the_request_file_is_read_about_once_a_second(tmp_path, clock,
                                                      monkeypatch):
    looks = []
    real = vedirect.os.stat

    def counting(path, *args, **kwargs):
        if str(path).endswith("request.json"):
            looks.append(clock.now)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(vedirect.os, "stat", counting)
    ask(tmp_path, 2.0)
    drain(writing_driver(tmp_path, Charger(clock, frames=100, step=0.25)))
    assert 20 <= len(looks) <= 30


def test_a_write_channel_needs_its_record_file():
    with pytest.raises(DriverError, match="together"):
        vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                         "request_file": "/x/request.json"}, {})
    with pytest.raises(DriverError, match="together"):
        vedirect.VedirectDriver("mppt", {"port": "/dev/fake",
                                         "record_file": "/x/record.json"}, {})


@pytest.mark.parametrize("age,sent", [(600, True), (3100, False),
                                      (7 * 86400, False), (-3600, False)])
def test_a_request_too_old_when_its_set_would_go_out_is_skipped(
        tmp_path, clock, age, sent):
    """A request lives no longer than the intent that wrote it. Its Set
    would go out about 600 s after it is left, so a request stamped 600 s
    back is 1200 s old then, and one stamped 3100 s back is past the hour.
    A stamp later than the clock reads has no age that can be told."""
    ask(tmp_path, 8.0, monotonic=clock.now - age)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert bool(charger.sets) is sent
    assert readings[-1]["cfg_write_result"] == (
        vedirect.WRITE_OK if sent else vedirect.WRITE_SKIPPED)


def test_a_request_from_another_boot_is_skipped_on_a_restored_clock(
        tmp_path, clock):
    """The request was written early in a boot that has ended. After the
    reboot the monotonic clock starts again near zero, so the stamp alone
    would look ten minutes old. The wall clock is restored to just after
    the request was written, so the file looks a minute old too."""
    ask(tmp_path, 8.0, monotonic=20.0)
    clock.boot, clock.now = "boot-b", 30.0
    stamp = time.time() - 60
    os.utime(tmp_path / "request.json", (stamp, stamp))
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_SKIPPED}
    assert record(tmp_path) == kept(1, vedirect.WRITE_SKIPPED)


@pytest.mark.parametrize("step", [10 * 86400, -10 * 86400])
def test_a_wall_clock_step_after_a_fresh_request_changes_nothing(
        tmp_path, clock, monkeypatch, step):
    """The wall clock syncs days ahead after a stale restore, or is set
    back. The request is as old as the monotonic clock says, and is sent."""
    ask(tmp_path, 8.0)
    real = time.time
    monkeypatch.setattr(vedirect.time, "time", lambda: real() + step)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert [value for _, value in charger.sets] == [800]
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_OK


def test_a_driver_that_cannot_tell_its_boot_sends_nothing(tmp_path, clock,
                                                          capsys):
    ask(tmp_path, 8.0)
    clock.boot = None
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED
    said = capsys.readouterr().err
    assert "request 1 skipped: boot not known" in said
    assert "another boot" not in said


@pytest.mark.parametrize("stamps", [
    {"boot_id": DROP}, {"boot_id": ""}, {"boot_id": None}, {"boot_id": 7},
    {"boot_id": ["boot-a"]}, {"monotonic": DROP}, {"monotonic": "1000"},
    {"monotonic": None}, {"monotonic": True}, {"monotonic": float("nan")},
    {"monotonic": float("inf")}])
def test_a_request_without_its_boot_and_clock_stamps_is_refused(
        tmp_path, clock, stamps):
    ask(tmp_path, 8.0, **stamps)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_REFUSED}
    assert record(tmp_path) == kept(1, vedirect.WRITE_REFUSED, handled=None)


@pytest.mark.parametrize("text,expected", [("3f2a-9c\n", "3f2a-9c"),
                                           ("", None), ("\n", None)])
def test_the_boot_id_is_read_from_the_kernel(tmp_path, monkeypatch, text,
                                             expected):
    path = tmp_path / "boot_id"
    path.write_text(text)
    monkeypatch.setattr(vedirect, "BOOT_ID_PATH", str(path))
    assert vedirect.boot_id() == expected


def test_a_kernel_that_gives_no_boot_id_gives_none(tmp_path, monkeypatch):
    monkeypatch.setattr(vedirect, "BOOT_ID_PATH", str(tmp_path / "missing"))
    assert vedirect.boot_id() is None


def test_a_request_replaced_during_its_check_is_not_sent(tmp_path, clock):
    """The file is read again just before the Set, so a request the
    controller has replaced is never carried out."""
    def replace_on_check(charger, data):
        due = clock.now >= 1000.0 + vedirect.MIN_WRITE_GAP_SECONDS
        if due and data == GET_ABSORPTION and not replaced:
            replaced.append(True)
            ask(tmp_path, 6.0, 2)

    replaced = []
    ask(tmp_path, 8.0, 1)
    charger = Charger(clock, on_write=replace_on_check)
    readings = drain(writing_driver(tmp_path, charger))
    assert replaced
    assert [value for _, value in charger.sets] == [600]
    assert last_write(readings) == {"cfg_write_id": 2.0,
                                    "cfg_write_result": vedirect.WRITE_OK}


def test_removing_the_record_has_the_waiting_request_judged_again(tmp_path,
                                                                  clock):
    ask(tmp_path, 8.0)
    drain(writing_driver(tmp_path, Charger(clock)))
    os.remove(tmp_path / "record.json")
    again = Charger(clock, absorption=800)
    readings = drain(writing_driver(tmp_path, again))
    assert again.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED
    assert record(tmp_path) == kept(1, vedirect.WRITE_SKIPPED)


def test_a_pipe_at_the_request_path_does_not_hang_the_stream(tmp_path,
                                                             clock):
    """Run on a thread with a deadline, so a stream that blocks on the pipe
    fails here and does not hold the suite."""
    import threading
    os.mkfifo(tmp_path / "request.json")
    charger = Charger(clock)
    readings = []
    worker = threading.Thread(target=lambda: readings.extend(
        drain(writing_driver(tmp_path, charger))), daemon=True)
    worker.start()
    worker.join(20)
    assert not worker.is_alive(), "the stream blocked on the pipe"
    assert len(readings) == 200
    assert charger.sets == []


@pytest.mark.parametrize("late,result", [
    ({"echo_delay": 2}, vedirect.WRITE_OK),
    ({"readback_delay": 2}, vedirect.WRITE_OK),
    ({"echo_delay": 6}, vedirect.WRITE_FAILED),
    ({"readback_delay": 6}, vedirect.WRITE_FAILED)])
def test_a_reply_counts_only_within_the_limit(tmp_path, clock, late, result):
    """Frames come every half second around the write: two frames late is
    one second, inside the limit, and six is three, past it. A reply past
    the limit settles nothing and starts nothing."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=400, fine_from=110, **late)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": result}
    assert record(tmp_path) == kept(1, result)
    if "echo_delay" in late and result == vedirect.WRITE_FAILED:
        # The late echo asks for no readback: what follows the Set is the
        # fresh round after the write, in its own order.
        index = charger.sent.index(vedirect.hex_set_absorption_time(800))
        assert charger.sent[index + 1] == vedirect.hex_get(
            vedirect.SETTINGS[0][1])
        assert charger.sent[index + 1:].count(GET_ABSORPTION) == 1


def test_the_echo_has_its_whole_limit_after_a_slow_record_write(
        tmp_path, clock, monkeypatch):
    """The record is synced to the card before the Set, and here that takes
    a second and a half. The echo, a second after the Set, still counts."""
    real = vedirect.write_record

    def slow(*args):
        clock.now += 1.5
        real(*args)

    monkeypatch.setattr(vedirect, "write_record", slow)
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=400, fine_from=110, echo_delay=2)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_OK}


def test_the_echo_limit_is_counted_from_the_set_not_from_the_check(
        tmp_path, clock):
    """Each answer to the check takes half a second, so the Set goes out a
    second after the check began. The echo, a second and a half after the
    Set, still counts."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=400, fine_from=110, get_delay=1,
                      echo_delay=3)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_OK}


@pytest.mark.parametrize("answer", [
    {"reply_flags": {vedirect.BATTERY_TYPE: vedirect.FLAG_UNKNOWN_ID}},
    {"reply_sizes": {vedirect.BATTERY_TYPE: 2}},
    {"reply_flags": {vedirect.ABSORPTION_TIME_LIMIT:
                     vedirect.FLAG_NOT_SUPPORTED}},
    {"reply_sizes": {vedirect.ABSORPTION_TIME_LIMIT: 1}}])
def test_a_check_answered_with_flags_or_the_wrong_size_is_skipped(
        tmp_path, clock, answer):
    """Each answer carries the value that would let the Set go out, so only
    its flags or its size can stop it."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, **answer)
    readings = drain(writing_driver(tmp_path, charger))
    assert charger.sets == []
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_SKIPPED


@pytest.mark.parametrize("spoil", [
    {"reply_flags": vedirect.FLAG_PARAMETER_ERROR}, {"reply_sizes": 4}])
def test_a_readback_with_flags_or_the_wrong_size_is_failed(tmp_path, clock,
                                                            spoil):
    """The readback carries the value asked for, so only its flags or its
    size can fail the write."""
    def after_the_set(charger, data):
        if vedirect.hex_parse(data)[0] == vedirect.SET:
            for key, value in spoil.items():
                getattr(charger, key)[vedirect.ABSORPTION_TIME_LIMIT] = value

    ask(tmp_path, 8.0)
    charger = Charger(clock, on_write=after_the_set)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_FAILED}
    assert record(tmp_path) == kept(1, vedirect.WRITE_FAILED)


@pytest.mark.parametrize("step,charger_says,other,sent,result", [
    ("battery", {"battery": 8}, (vedirect.ADAPTIVE_MODE, 255, 1), 0,
     vedirect.WRITE_SKIPPED),
    ("absorption", {"absorption": 800}, (vedirect.ABSORPTION_VOLTAGE, 200, 2),
     0, vedirect.WRITE_SKIPPED),
    ("readback", {}, (vedirect.ABSORPTION_VOLTAGE, 800, 2), 1,
     vedirect.WRITE_FAILED)])
def test_an_answer_for_another_register_settles_no_step(
        tmp_path, clock, step, charger_says, other, sent, result):
    """The answer a step waits for never comes. An answer for another
    register comes in its place, with the value that would settle the step
    the other way."""
    waited = GET_BATTERY if step == "battery" else GET_ABSORPTION
    state = {"set": False, "done": False}

    def answer_another(charger, data):
        charger.answers = True
        if vedirect.hex_parse(data)[0] == vedirect.SET:
            state["set"] = True
        due = clock.now >= 1000.0 + vedirect.MIN_WRITE_GAP_SECONDS
        if (due and data == waited and not state["done"]
                and state["set"] is (step == "readback")):
            state["done"] = True
            charger.answers = False
            charger.replies.append((charger.frame_index, reply(*other)))

    ask(tmp_path, 8.0)
    charger = Charger(clock, on_write=answer_another, **charger_says)
    readings = drain(writing_driver(tmp_path, charger))
    assert state["done"]
    assert len(charger.sets) == sent
    assert readings[-1]["cfg_write_result"] == result


def test_a_request_file_that_cannot_be_read_for_a_while_is_read_again(
        tmp_path, clock, monkeypatch, capsys):
    real = vedirect._read_regular
    failed = []

    def failing(path, limit):
        if path.endswith("request.json") and len(failed) < 3:
            failed.append(path)
            raise OSError(5, "the read fails for a while")
        return real(path, limit)

    monkeypatch.setattr(vedirect, "_read_regular", failing)
    ask(tmp_path, 8.0)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(failed) == 3
    assert [value for _, value in charger.sets] == [800]
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_OK
    said = [line for line in capsys.readouterr().err.splitlines()
            if "cannot be read" in line]
    assert len(said) == 1


def test_a_torn_request_file_is_read_again_and_said_once(tmp_path, clock,
                                                         capsys, monkeypatch):
    reads = []
    real = vedirect._read_regular

    def counting(path, limit):
        if path.endswith("request.json"):
            reads.append(path)
        return real(path, limit)

    monkeypatch.setattr(vedirect, "_read_regular", counting)
    (tmp_path / "request.json").write_text("{")
    drain(writing_driver(tmp_path, Charger(clock, frames=50)))
    assert len(reads) >= 40
    said = [line for line in capsys.readouterr().err.splitlines()
            if "does not hold a request" in line]
    assert len(said) == 1


def _open_descriptors():
    return len(os.listdir("/dev/fd"))


def test_reading_a_directory_leaves_no_descriptor_open(tmp_path):
    folder = tmp_path / "request.json"
    folder.mkdir()
    before = _open_descriptors()
    for _ in range(20):
        with pytest.raises(ValueError):
            vedirect._read_regular(str(folder), vedirect.MAX_REQUEST_BYTES)
    assert _open_descriptors() == before


def test_a_directory_at_the_request_path_leaves_no_descriptor_open(tmp_path,
                                                                  clock):
    (tmp_path / "request.json").mkdir()
    before = _open_descriptors()
    charger = Charger(clock, frames=100)
    readings = drain(writing_driver(tmp_path, charger))
    assert _open_descriptors() == before
    assert len(readings) == 100
    assert charger.sets == []


def _record_writes(monkeypatch, clock):
    """Every record write, as (time, handled, id, result)."""
    writes = []
    real = vedirect.write_record

    def counting(path, handled, request_id, result):
        writes.append((clock.now, handled, request_id, result))
        real(path, handled, request_id, result)

    monkeypatch.setattr(vedirect, "write_record", counting)
    return writes


def test_refusals_every_second_keep_the_record_once_in_ten_seconds(
        tmp_path, clock, monkeypatch):
    writes = _record_writes(monkeypatch, clock)

    def every_second(index, now):
        if index <= 100:
            ask(tmp_path, 12.0, index)

    charger = Charger(clock, frames=130, step=1.0, on_frame=every_second)
    readings = drain(writing_driver(tmp_path, charger))
    assert readings[-1]["cfg_write_id"] == 100.0
    times = [at for at, _, _, _ in writes]
    assert len(times) <= 12
    assert all(later - earlier >= vedirect.RECORD_SPACING_SECONDS
               for earlier, later in zip(times, times[1:]))
    assert record(tmp_path) == kept(100, vedirect.WRITE_REFUSED, handled=None)


def test_skips_every_second_keep_the_record_once_in_ten_seconds(
        tmp_path, clock, monkeypatch):
    """A preset battery type skips every request, and each skip uses up its
    id. The record ends holding the last one."""
    writes = _record_writes(monkeypatch, clock)

    def every_second(index, now):
        if 600 <= index <= 700:
            ask(tmp_path, 8.0, index)

    charger = Charger(clock, frames=760, step=1.0, battery=8,
                      on_frame=every_second)
    readings = drain(writing_driver(tmp_path, charger))
    assert readings[-1]["cfg_write_id"] == 700.0
    times = [at for at, _, _, _ in writes]
    assert len(times) <= 12
    assert all(later - earlier >= vedirect.RECORD_SPACING_SECONDS
               for earlier, later in zip(times, times[1:]))
    assert record(tmp_path) == kept(700, vedirect.WRITE_SKIPPED)


def test_a_set_keeps_its_record_at_once_after_spaced_refusals(
        tmp_path, clock, monkeypatch):
    """The second refusal waits on the spacing, and its time comes while
    the Set's echo is awaited. The record before the Set and every record
    after it name the Set's id as handled."""
    writes = _record_writes(monkeypatch, clock)

    def requests(index, now):
        if index == 192:                      # 1591 s
            ask(tmp_path, 12.0, 1)
        elif index == 194:
            ask(tmp_path, 12.0, 2)
        elif index == 196:
            ask(tmp_path, 8.0, 3)

    charger = Charger(clock, frames=260, fine_from=110, echo_delay=3,
                      on_frame=requests)
    drain(writing_driver(tmp_path, charger))
    assert [value for _, value in charger.sets] == [800]
    assert [entry[1:] for entry in writes] == [
        (None, 1, vedirect.WRITE_REFUSED), (3, 3, vedirect.WRITE_FAILED),
        (3, 3, vedirect.WRITE_OK)]


def test_the_outcome_of_a_set_is_kept_at_once_after_a_refusal(
        tmp_path, clock, monkeypatch):
    """A refusal five seconds before the Set starts the spacing. The Set's
    outcome is kept as it is known, not when the spacing has passed."""
    writes = _record_writes(monkeypatch, clock)

    def requests(index, now):
        if index == 119:                      # 1595 s
            ask(tmp_path, 12.0, 1)
        elif index == 120:
            ask(tmp_path, 8.0, 2)

    charger = Charger(clock, on_frame=requests)
    drain(writing_driver(tmp_path, charger))
    (set_at, _), = charger.sets
    assert writes == [(1595.0, None, 1, vedirect.WRITE_REFUSED),
                      (set_at, 2, 2, vedirect.WRITE_FAILED),
                      (set_at, 2, 2, vedirect.WRITE_OK)]


def test_the_echo_and_the_readback_share_the_limit_from_the_set(tmp_path,
                                                               clock):
    """The echo comes a second and a half after the Set, and the readback a
    second after the echo: two and a half seconds from the Set, past the
    limit."""
    ask(tmp_path, 8.0)
    charger = Charger(clock, frames=400, fine_from=110, echo_delay=3,
                      readback_delay=2)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_FAILED}


def test_an_echo_for_another_register_confirms_nothing(tmp_path, clock):
    """The echo of the Set never comes. An echo for another register comes
    in its place, carrying the value asked for."""
    def echo_another(charger, data):
        if vedirect.hex_parse(data)[0] == vedirect.SET:
            charger.replies.append((charger.frame_index, vedirect.hex_frame(
                vedirect.SET, vedirect.ABSORPTION_VOLTAGE.to_bytes(2, "little")
                + b"\x00" + (800).to_bytes(2, "little"))))

    ask(tmp_path, 8.0)
    charger = Charger(clock, echo=False, on_write=echo_another)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(charger.sets) == 1
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_FAILED}


def test_a_damaged_record_skips_the_first_request_that_comes_later(
        tmp_path, clock, capsys):
    """The record names request 5 as failed, and has no handled id. No
    request is there at the start. Request 5 comes later, and is skipped
    without a Set; request 6 after it is sent."""
    def later(index, now):
        if index == 30:
            ask(tmp_path, 8.0, 5)
        elif index == 150:
            ask(tmp_path, 6.0, 6)

    (tmp_path / "record.json").write_text('{"id": 5, "result": 0.0}')
    charger = Charger(clock, frames=300, on_frame=later)
    readings = drain(writing_driver(tmp_path, charger))
    assert last_write(readings[35:40]) == {
        "cfg_write_id": 5.0, "cfg_write_result": vedirect.WRITE_SKIPPED}
    assert [value for _, value in charger.sets] == [600]
    assert record(tmp_path) == kept(6, vedirect.WRITE_OK)
    said = capsys.readouterr().err
    assert said.count("cannot be read, so the first request read") == 1
    assert "request 5 skipped: the record was damaged" in said


def test_a_request_with_no_usable_id_does_not_end_a_damaged_record(
        tmp_path, clock):
    """The refusal is published, and the damaged record is left as it is,
    so a restart still finds it damaged."""
    kept_then = []

    def later(index, now):
        if index == 30:
            (tmp_path / "request.json").write_text(
                json.dumps({"absorption_time_hours": 8.0}))
        elif index == 35:
            kept_then.append((tmp_path / "record.json").read_text())
        elif index == 40:
            ask(tmp_path, 8.0, 5)

    (tmp_path / "record.json").write_text("{")
    charger = Charger(clock, frames=200, on_frame=later)
    readings = drain(writing_driver(tmp_path, charger))
    assert last_write(readings[32:35]) == {
        "cfg_write_id": float(vedirect.NO_REQUEST_ID),
        "cfg_write_result": vedirect.WRITE_REFUSED}
    assert kept_then == ["{"]
    assert charger.sets == []
    assert last_write(readings) == {"cfg_write_id": 5.0,
                                    "cfg_write_result": vedirect.WRITE_SKIPPED}
    assert record(tmp_path) == kept(5, vedirect.WRITE_SKIPPED)


@pytest.mark.parametrize("failing", [1, 2])
def test_a_read_that_fails_when_the_request_falls_due_drops_nothing(
        tmp_path, clock, monkeypatch, failing):
    """The request file is read as the check begins and again just before
    the Set. One of those reads fails once, and the file is unchanged. The
    request is read again and sent."""
    real = vedirect._read_regular
    due_reads = []

    def failing_once(path, limit):
        if (path.endswith("request.json")
                and clock.now >= 1000.0 + vedirect.MIN_WRITE_GAP_SECONDS):
            due_reads.append(clock.now)
            if len(due_reads) == failing:
                raise OSError(5, "the read fails once")
        return real(path, limit)

    monkeypatch.setattr(vedirect, "_read_regular", failing_once)
    ask(tmp_path, 8.0)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(due_reads) > failing
    assert [value for _, value in charger.sets] == [800]
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_OK


def test_a_late_answer_to_the_settings_round_is_not_taken_for_the_check(
        tmp_path, clock):
    """The round asks for the battery type and gets its answer two frames
    late, still saying user defined. Between the two, the charger is put on
    a preset and the request comes. The check takes its own answer."""
    state = {}

    def late_round_answer(charger, data):
        charger.get_delay = 0
        due = clock.now >= 1000.0 + vedirect.MIN_WRITE_GAP_SECONDS
        if due and data == GET_BATTERY and "round" not in state:
            state["round"] = charger.frame_index
            charger.get_delay = 2

    def preset_then_ask(index, now):
        if "round" in state and index == state["round"] + 1:
            charger.registers[vedirect.BATTERY_TYPE] = 8
        if "round" in state and index == state["round"] + 2:
            ask(tmp_path, 8.0)

    charger = Charger(clock, on_write=late_round_answer,
                      on_frame=preset_then_ask)
    readings = drain(writing_driver(tmp_path, charger))
    assert "round" in state
    assert charger.sets == []
    assert last_write(readings) == {"cfg_write_id": 1.0,
                                    "cfg_write_result": vedirect.WRITE_SKIPPED}


def test_a_get_the_charger_never_answers_holds_the_check_back_only_a_while(
        tmp_path, clock):
    """The round's Get of the battery type gets no answer. A request that
    comes just after waits until that Get is taken as lost, and is then
    sent."""
    state = {}

    def lose_round_answer(charger, data):
        charger.answers = True
        due = clock.now >= 1000.0 + vedirect.MIN_WRITE_GAP_SECONDS
        if due and data == GET_BATTERY and "lost" not in state:
            state["lost"] = clock.now
            charger.answers = False

    def ask_soon(index, now):
        if "lost" in state and "asked" not in state:
            state["asked"] = now
            ask(tmp_path, 8.0)

    charger = Charger(clock, on_write=lose_round_answer, on_frame=ask_soon)
    readings = drain(writing_driver(tmp_path, charger))
    (sent_at, value), = charger.sets
    assert value == 800
    assert sent_at - state["lost"] >= vedirect.GET_LOST_SECONDS
    assert readings[-1]["cfg_write_result"] == vedirect.WRITE_OK


@pytest.mark.parametrize("call", ["read", "check", "raw"])
def test_the_poll_paths_write_nothing_with_a_request_file(tmp_path, call):
    ask(tmp_path, 8.0)
    driver = vedirect.VedirectDriver("mppt", {
        "port": "/dev/fake", "frame_timeout": UNBOUNDED,
        "request_file": str(tmp_path / "request.json"),
        "record_file": str(tmp_path / "record.json")}, {})
    driver._serial = ReplayPort(fx.frame(fx.SUNNY) * 3)
    getattr(driver, call)()
    assert driver._serial.sent == []
    assert not (tmp_path / "record.json").exists()


@pytest.mark.parametrize("body", [
    {"handled": 1, "id": 1, "result": []},
    {"handled": 1, "id": 1, "result": {}},
    {"handled": 1, "id": 1, "result": "1"},
    {"handled": 1, "id": 1, "result": True},
    {"handled": 1, "id": 1, "result": float("nan")},
    {"handled": 1, "id": 1, "result": 10 ** 400},
    {"handled": 1, "id": 1, "result": 0.5},
    {"handled": 1, "id": 1},
    {"id": 1, "result": 0.0},
    {"handled": "1", "id": 1, "result": 1.0},
    {"handled": True, "id": 1, "result": 1.0},
    {"handled": 1, "id": [1], "result": 1.0},
    {"handled": 1, "id": True, "result": 1.0},
    {"handled": 1, "id": -2, "result": 1.0},
    {"handled": 1, "id": -1.0, "result": 1.0},
    [1, 1.0], "x"])
def test_a_record_of_the_wrong_shape_is_damaged(tmp_path, body):
    path = tmp_path / "record.json"
    path.write_text(json.dumps(body))
    with pytest.raises(vedirect.RecordDamaged):
        vedirect.read_record(str(path))


@pytest.mark.parametrize("body,expected", [
    ({"handled": 4, "id": 4, "result": 1.0}, (4, (4, 1.0))),
    ({"handled": 4, "id": 5, "result": -1}, (4, (5, -1.0))),
    ({"handled": None, "id": -1, "result": -1.0}, (None, (-1, -1.0)))])
def test_a_record_reads_back_what_was_kept(tmp_path, body, expected):
    path = tmp_path / "record.json"
    vedirect.write_record(str(path), body["handled"], body["id"],
                          body["result"])
    assert vedirect.read_record(str(path)) == expected


class BrokenLog:
    def write(self, text):
        raise OSError("the log cannot be written")

    def flush(self):
        raise OSError("the log cannot be written")


def test_a_log_that_cannot_be_written_changes_no_outcome(tmp_path, clock,
                                                         monkeypatch):
    monkeypatch.setattr(vedirect.sys, "stderr", BrokenLog())
    ask(tmp_path, 8.0)
    charger = Charger(clock)
    readings = drain(writing_driver(tmp_path, charger))
    assert len(readings) == 200
    assert record(tmp_path) == kept(1, vedirect.WRITE_OK)


def test_a_refusal_is_recorded_when_the_log_cannot_be_written(tmp_path, clock,
                                                              monkeypatch):
    monkeypatch.setattr(vedirect.sys, "stderr", BrokenLog())
    ask(tmp_path, 12.0)
    readings = drain(writing_driver(tmp_path, Charger(clock)))
    assert len(readings) == 200
    assert record(tmp_path) == kept(1, vedirect.WRITE_REFUSED, handled=None)


def test_what_a_request_names_is_quoted_in_the_log(tmp_path, clock, capsys):
    """A key with a line break in it cannot forge a line of its own."""
    ask(tmp_path, 8.0, **{"x\nabsorption time request 9 written": 1})
    drain(writing_driver(tmp_path, Charger(clock, frames=20)))
    lines = capsys.readouterr().err.splitlines()
    assert lines and all(line.startswith("absorption time ")
                         for line in lines)
    assert "'x\\nabsorption time request 9 written'" in lines[0]
    assert not any("request 9 written" in line and "refused" not in line
                   for line in lines)


def test_only_gets_and_the_absorption_set_are_ever_written(tmp_path, clock):
    """Whatever the request file says, every frame written is a Get of a
    setting with zero flags, or a Set of the absorption time from one to ten
    hours, and two Sets are ten minutes apart."""
    import random
    chooser = random.Random(5)
    values = [0.5, 1.0, 2.0, 8.0, 10.0, 11.0, 99.0, -1.0, "8", None, 3.333]
    start = clock.now

    def scribble(index, now):
        if index % 7 == 0:
            body = {"id": index, "absorption_time_hours":
                    chooser.choice(values), "boot_id": clock.boot,
                    "monotonic": now}
            if chooser.random() < 0.2:
                body["register"] = 0xEDF1
            (tmp_path / "request.json").write_text(json.dumps(body))
        elif index % 11 == 0:
            (tmp_path / "request.json").write_text("{torn")

    charger = Charger(clock, frames=1500, step=5.0, on_frame=scribble)
    drain(writing_driver(tmp_path, charger))
    registers = {reg for _, reg, _, _, _ in vedirect.SETTINGS}
    for frame in charger.sent:
        command, payload = vedirect.hex_parse(frame)
        if command == vedirect.GET:
            assert len(payload) == 3 and payload[2] == 0
            assert int.from_bytes(payload[0:2], "little") in registers
            continue
        assert command == vedirect.SET
        assert len(payload) == 5
        assert payload[0:3] == bytes([0xFB, 0xED, 0x00])
        assert 100 <= int.from_bytes(payload[3:], "little") <= 1000
    times = [start] + [at for at, _ in charger.sets]
    assert len(times) > 3
    assert all(later - earlier >= vedirect.MIN_WRITE_GAP_SECONDS
               for earlier, later in zip(times, times[1:]))


# -- a node switched between cables --------------------------------------

def opened_with(monkeypatch, ports, present):
    """The path the driver opens, given the paths that exist."""
    import serial
    seen = []

    def fake_serial(path, *args, **kwargs):
        seen.append(path)
        return SilentPort()
    monkeypatch.setattr(serial, "Serial", fake_serial)
    monkeypatch.setattr(vedirect.os.path, "exists", lambda p: p in present)
    driver = vedirect.VedirectDriver("mppt", {"port": ports}, {})
    driver._open()
    return seen, driver


def test_the_first_listed_cable_that_is_plugged_in_is_opened(monkeypatch):
    seen, driver = opened_with(monkeypatch, ["/dev/a", "/dev/b"], {"/dev/b"})
    assert seen == ["/dev/b"]
    assert driver.port == "/dev/b"


def test_the_first_listed_cable_wins_when_both_are_plugged_in(monkeypatch):
    seen, _ = opened_with(monkeypatch, ["/dev/a", "/dev/b"],
                          {"/dev/a", "/dev/b"})
    assert seen == ["/dev/a"]


def test_no_listed_cable_present_names_every_path(monkeypatch):
    with pytest.raises(DriverError) as exc:
        opened_with(monkeypatch, ["/dev/a", "/dev/b"], set())
    assert "/dev/a" in str(exc.value) and "/dev/b" in str(exc.value)


def test_one_path_is_opened_whether_or_not_it_is_there(monkeypatch):
    seen, _ = opened_with(monkeypatch, "/dev/a", set())
    assert seen == ["/dev/a"]


@pytest.mark.parametrize("ports", [[], [""], [1], ["/dev/a", None], {}])
def test_a_port_that_is_not_a_path_or_a_list_of_paths_is_refused(ports):
    with pytest.raises(DriverError):
        vedirect.VedirectDriver("mppt", {"port": ports}, {})

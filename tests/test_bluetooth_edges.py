"""What a Bluetooth read keeps when the radio misbehaves at its edges."""

import asyncio

import pytest

from monitoring.drivers import abc_bms, jbd
from monitoring.drivers.base import connected
from tests import abc_bms_fixtures as abc_fx
from tests import jbd_fixtures as fx


class AnsweringClient:
    """Answers each jbd register with its frame, then fails to disconnect
    the way the system bus library does when the disconnect loses its reply."""

    FRAMES = {jbd.BASIC: fx.basic_frame,
              jbd.CELLS: lambda: fx.cells_frame(fx.REAL_CELL_MILLIVOLTS),
              jbd.HARDWARE: fx.hardware_frame}

    def __init__(self, address, timeout, ignore_first=0):
        self.notify = None
        self.disconnected = False
        self.ignore_first = ignore_first
        self.writes = []

    def __call__(self, address, timeout):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.disconnected = True
        raise EOFError()

    async def start_notify(self, _uuid, callback):
        self.notify = callback

    async def stop_notify(self, _uuid):
        pass

    async def write_gatt_char(self, _uuid, data, response=False):
        register = data[2]
        self.writes.append(register)
        if len(self.writes) <= self.ignore_first:
            return
        self.notify(None, bytearray(self.FRAMES[register]()))


def test_a_complete_read_survives_a_failed_disconnect():
    client = AnsweringClient("AA:BB:CC:DD:EE:FF", 5.0)
    transport = jbd._BleakTransport("AA:BB:CC:DD:EE:FF", 5.0, 0.05, client)
    messages = transport.exchange((jbd.BASIC, jbd.CELLS, jbd.HARDWARE))
    assert {jbd.BASIC, jbd.CELLS, jbd.HARDWARE} <= set(messages)
    assert client.disconnected


def test_a_failure_inside_the_connection_still_propagates():
    client = AnsweringClient("AA:BB:CC:DD:EE:FF", 5.0)

    async def body():
        async with connected(client):
            raise ValueError("no reply")

    with pytest.raises(ValueError):
        asyncio.run(body())
    assert client.disconnected


def test_a_register_the_pack_lets_go_by_is_asked_again():
    client = AnsweringClient("AA:BB:CC:DD:EE:FF", 5.0, ignore_first=1)
    transport = jbd._BleakTransport("AA:BB:CC:DD:EE:FF", 5.0, 0.05, client)
    messages = transport.exchange((jbd.BASIC, jbd.CELLS, jbd.HARDWARE))
    assert {jbd.BASIC, jbd.CELLS, jbd.HARDWARE} <= set(messages)
    assert client.writes == [jbd.BASIC, jbd.CELLS, jbd.HARDWARE, jbd.BASIC]


class LateClient(AnsweringClient):
    """Answers each request only when the next one is written, so every
    reply lands after the settle gap of the request it answers."""

    def __init__(self, address, timeout):
        AnsweringClient.__init__(self, address, timeout)
        self.pending = None

    async def write_gatt_char(self, _uuid, data, response=False):
        register = data[2]
        self.writes.append(register)
        if self.pending is not None:
            self.notify(None, bytearray(self.FRAMES[self.pending]()))
        self.pending = register


def test_a_late_reply_is_credited_to_the_register_it_carries():
    """The basic reply arrives while the cells request waits. It answers the
    basic request, so the register asked again is the last one, whose reply
    has not come, and never one that was answered."""
    client = LateClient("AA:BB:CC:DD:EE:FF", 5.0)
    transport = jbd._BleakTransport("AA:BB:CC:DD:EE:FF", 5.0, 0.05, client)
    messages = transport.exchange((jbd.BASIC, jbd.CELLS, jbd.HARDWARE))
    assert client.writes == [jbd.BASIC, jbd.CELLS, jbd.HARDWARE,
                             jbd.HARDWARE]
    assert {jbd.BASIC, jbd.CELLS, jbd.HARDWARE} <= set(messages)


class LateAbcClient(AnsweringClient):
    """An ABC-BMS pack whose temperature reply to the first command arrives
    only when the second is written, and which never answers the second."""

    def __init__(self):
        AnsweringClient.__init__(self, "AA:BB:CC:DD:EE:03", 5.0)

    async def write_gatt_char(self, _uuid, data, response=False):
        code = data[1]
        self.writes.append(code)
        if code == 0xC1:
            self.notify(None, bytearray(abc_fx.status_frame()))
        elif code == 0xC2:
            self.notify(None, bytearray(abc_fx.frame(0xF2, b"\x01\x01\x02"
                                                     b"\x19\x00\x18\x00")))
        elif code == 0xC4:
            self.notify(None, bytearray(abc_fx.frame(0xF9, b"")))


def test_a_late_abc_reply_does_not_answer_the_command_that_was_waiting():
    client = LateAbcClient()
    transport = abc_bms._BleakTransport("AA:BB:CC:DD:EE:03", 5.0, 0.05, client)
    messages = transport.exchange(abc_bms.READ_COMMANDS)
    assert client.writes == [0xC1, 0xC2, 0xC4]
    assert 0xF2 in messages
    assert messages[abc_bms.UNANSWERED] == [0xC2]


def test_a_silent_first_command_is_reported_when_the_second_answers():
    from monitoring.drivers import abc_bms
    replies = [0xF0, 0xF3, 0xF4, 0xF4, 0xF9]
    unanswered = abc_bms.unanswered_commands(
        abc_bms.READ_COMMANDS, [0, 0, 4], replies)
    assert unanswered == [0xC1]


def test_a_normal_exchange_leaves_no_command_unanswered():
    from monitoring.drivers import abc_bms
    replies = [0xF0, 0xF2, 0xF0, 0xF3, 0xF4, 0xF9]
    unanswered = abc_bms.unanswered_commands(
        abc_bms.READ_COMMANDS, [0, 2, 5], replies)
    assert unanswered == []

"""The one write the shunt driver can make: lower the state of charge."""

import json

import pytest

from monitoring.drivers import base, qinglan
from monitoring.drivers.base import DriverError
from tests import qinglan_fixtures as fx
from tests.test_qinglan import radio, transport_using

ADDRESS = fx.REAL_ADDRESS
NOW = 1_000_000.0


@pytest.fixture(autouse=True)
def no_abandoned_reads_between_tests():
    base._ABANDONED.clear()
    yield
    base._ABANDONED.clear()


class Transport(fx.FakeTransport):
    """A prepared transport that also takes a write."""

    def __init__(self, messages, echoed=True, fail=False):
        super().__init__(messages)
        self.written = []
        self.echoed = echoed
        self.fail = fail

    def write(self, frame):
        self.written.append(bytes(frame))
        if self.fail:
            raise DriverError("link lost")
        return self.echoed


def driver(tmp_path, transport, now=NOW):
    return qinglan.QinlanDriver("shunt", {
        "address": "C8:47:80:52:16:A9", "transport": transport,
        "soc_request_file": str(tmp_path / "request.json"),
        "soc_record_file": str(tmp_path / "record.json"),
        "clock": lambda: now}, {})


def ask(tmp_path, percent=70, at=NOW - 60, **extra):
    request = dict({"percent": percent, "requested_at": at}, **extra)
    (tmp_path / "request.json").write_text(json.dumps(request))


def record(tmp_path):
    return json.loads((tmp_path / "record.json").read_text())


# -- what can be encoded -----------------------------------------------------

def test_the_only_write_frame_is_a_state_of_charge():
    assert qinglan.soc_write_frame(1, 75) == bytes.fromhex("f9 01 e6 0000004b")
    assert qinglan.soc_write_frame(7, 1)[2] == 0xE6


@pytest.mark.parametrize("percent", [0, 100, -1, 75.0, "75", True, None])
def test_a_percent_outside_one_to_ninety_nine_cannot_be_encoded(percent):
    with pytest.raises(DriverError):
        qinglan.soc_write_frame(1, percent)


@pytest.mark.parametrize("address", [0, 256, True, "1", None])
def test_a_bad_bus_address_cannot_be_encoded(address):
    with pytest.raises(DriverError):
        qinglan.soc_write_frame(address, 75)


def test_a_read_request_still_refuses_every_write_command():
    for command in (qinglan.SOC_COMMAND, qinglan.WRITE_PREFIX, 0xD4, 0xE7):
        with pytest.raises(DriverError):
            qinglan.request(command, 1)


# -- serving a request -------------------------------------------------------

def test_a_request_below_the_reading_is_written_and_recorded(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert transport.written == [qinglan.soc_write_frame(ADDRESS, 70)]
    assert not (tmp_path / "request.json").exists()
    assert record(tmp_path)["last_write_percent"] == 70
    assert record(tmp_path)["last_write_confirmed"] is True
    assert out["soc_write_at"] == NOW and out["soc_write_percent"] == 70.0


def test_a_write_the_shunt_did_not_echo_is_recorded_unconfirmed(tmp_path):
    transport = Transport(fx.real_messages(), echoed=False)
    ask(tmp_path, 70)
    driver(tmp_path, transport).read()
    assert record(tmp_path)["last_write_confirmed"] is False
    assert not (tmp_path / "request.json").exists()


def test_a_write_that_failed_to_send_is_left_to_try_again(tmp_path):
    transport = Transport(fx.real_messages(), fail=True)
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert (tmp_path / "request.json").exists()
    assert "soc_write_at" not in out
    assert not (tmp_path / "record.json").exists()


@pytest.mark.parametrize("request_body, reason", [
    ({"percent": 80, "requested_at": NOW - 60}, "only lowers"),
    ({"percent": 79, "requested_at": NOW - 60}, "only lowers"),
    ({"percent": 100, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": 0, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": 70.5, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": True, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": 70, "requested_at": NOW - 7200}, "an hour old"),
    ({"percent": 70, "requested_at": NOW + 600}, "an hour old"),
    ({"percent": 70}, "missing its time"),
])
def test_a_request_that_breaks_a_rule_is_refused_with_its_reason(
        tmp_path, request_body, reason):
    transport = Transport(fx.real_messages())
    (tmp_path / "request.json").write_text(json.dumps(request_body))
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert not (tmp_path / "request.json").exists()
    assert reason in record(tmp_path)["last_refusal"]
    assert reason in out["soc_write_refused"]


def test_a_second_write_inside_twenty_hours_is_refused(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    driver(tmp_path, transport).read()
    ask(tmp_path, 60, at=NOW + 3600 - 60)
    driver(tmp_path, transport, now=NOW + 3600).read()
    assert len(transport.written) == 1
    assert "twenty hours" in record(tmp_path)["last_refusal"]
    ask(tmp_path, 60, at=NOW + 21 * 3600 - 60)
    driver(tmp_path, transport, now=NOW + 21 * 3600).read()
    assert len(transport.written) == 2


def test_a_request_file_that_is_not_an_object_is_ignored(tmp_path):
    transport = Transport(fx.real_messages())
    (tmp_path / "request.json").write_text("[1, 2]")
    driver(tmp_path, transport).read()
    assert transport.written == []


def test_no_request_means_no_write_and_the_last_write_is_still_published(
        tmp_path):
    transport = Transport(fx.real_messages())
    (tmp_path / "record.json").write_text(json.dumps(
        {"last_write_at": 5.0, "last_write_percent": 66}))
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert out["soc_write_at"] == 5.0 and out["soc_write_percent"] == 66.0


def test_without_the_two_files_the_driver_never_writes(tmp_path):
    transport = Transport(fx.real_messages())
    plain = qinglan.QinlanDriver(
        "shunt", {"address": "C8:47:80:52:16:A9", "transport": transport}, {})
    out = plain.read()
    assert transport.written == [] and "soc_write_at" not in out


def test_one_file_without_the_other_is_refused(tmp_path):
    with pytest.raises(DriverError):
        qinglan.QinlanDriver("shunt", {
            "address": "C8:47:80:52:16:A9",
            "soc_request_file": str(tmp_path / "r.json")}, {})


# -- on the wire ---------------------------------------------------------------

def test_the_real_transport_writes_the_frame_and_reads_the_echo():
    frame = qinglan.soc_write_frame(ADDRESS, 70)
    client = radio(replies={qinglan.WRITE_PREFIX: frame})
    assert transport_using(client).write(frame) is True
    assert client.writes == [frame]


def test_a_frame_the_shunt_does_not_echo_is_reported_unconfirmed():
    frame = qinglan.soc_write_frame(ADDRESS, 70)
    client = radio(replies={})
    assert transport_using(client, settle=0.01).write(frame) is False
    assert client.writes == [frame]


def test_a_read_never_sends_the_write_prefix():
    client = radio()
    driver_ = qinglan.QinlanDriver("shunt", {
        "address": "C8:47:80:52:16:A9",
        "transport": transport_using(client)}, {})
    driver_.read()
    assert all(written[0] != qinglan.WRITE_PREFIX
               for written in client.writes)

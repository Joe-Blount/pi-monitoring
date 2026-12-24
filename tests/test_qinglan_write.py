"""The one write the shunt driver can make: lower the state of charge."""

import json
import os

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

    def write(self, percent, authorize=None):
        if authorize is not None and not authorize():
            raise DriverError("withdrawn")
        self.written.append(percent)
        if self.fail:
            raise DriverError("link lost")
        return self.echoed


def driver(tmp_path, transport, now=NOW, record=None):
    return qinglan.QinlanDriver("shunt", {
        "address": "C8:47:80:52:16:A9", "transport": transport,
        "soc_request_file": str(tmp_path / "request.json"),
        "soc_record_file": str(record or tmp_path / "record.json"),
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
    assert qinglan.soc_write_frame(1, 100) == bytes.fromhex(
        "f9 01 e6 00000064")


@pytest.mark.parametrize("percent", [0, 101, -1, 75.0, "75", True, None])
def test_a_percent_outside_one_to_ninety_nine_and_one_hundred_cannot_be_encoded(
        percent):
    with pytest.raises(DriverError):
        qinglan.soc_write_frame(1, percent)


@pytest.mark.parametrize("address", [0, 256, True, "1", None])
def test_a_bad_bus_address_cannot_be_encoded(address):
    with pytest.raises(DriverError):
        qinglan.soc_write_frame(address, 75)


def test_a_read_request_refuses_every_write_command():
    for command in (qinglan.SOC_COMMAND, qinglan.WRITE_PREFIX, 0xD4, 0xE7):
        with pytest.raises(DriverError):
            qinglan.request(command, 1)


# -- serving a request -------------------------------------------------------

def test_a_request_below_the_reading_is_written_and_recorded(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert transport.written == [70]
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


def test_a_write_never_sent_leaves_the_request_and_no_attempt(tmp_path):
    transport = Transport(fx.real_messages(), fail=True)
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert (tmp_path / "request.json").exists()
    assert "soc_write_at" not in out
    assert "last_write_at" not in record(tmp_path)


@pytest.mark.parametrize("request_body, reason", [
    ({"percent": 80, "requested_at": NOW - 60}, "only lowers"),
    ({"percent": 79, "requested_at": NOW - 60}, "only lowers"),
    ({"percent": 100, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": 100, "reason": "ceiling", "requested_at": NOW - 60},
     "whole percent"),
    ({"percent": 0, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": 70.5, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": True, "requested_at": NOW - 60}, "whole percent"),
    ({"percent": 70, "requested_at": NOW - 700}, "too old"),
    ({"percent": 70, "requested_at": NOW + 600}, "too old"),
    ({"percent": 70}, "missing its time"),
    ({"percent": 30, "requested_at": NOW - 60}, "at most 40 points"),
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


def test_a_reading_that_cannot_be_cross_checked_is_not_trusted_to_lower(
        tmp_path):
    messages = {qinglan.LIVE: fx.frame(fx.REAL_LIVE_SERIES[0])}
    transport = Transport(messages)
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "cross-checked" in out["soc_write_refused"]


def test_a_second_write_inside_twenty_hours_is_refused(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    driver(tmp_path, transport).read()
    ask(tmp_path, 60, at=NOW + 3600 - 60)
    driver(tmp_path, transport, now=NOW + 3600).read()
    assert transport.written == [70]
    assert "twenty hours" in record(tmp_path)["last_refusal"]
    ask(tmp_path, 60, at=NOW + 21 * 3600 - 60)
    driver(tmp_path, transport, now=NOW + 21 * 3600).read()
    assert transport.written == [70, 60]


@pytest.mark.parametrize("damage", [
    "{not json", '{"last_write_at": "yesterday"}', '{"last_write_at": NaN}',
    '[1]', '{"last_write_at": null, "last_write_percent": 70}'])
def test_a_damaged_record_cannot_vouch_for_the_twenty_hours(tmp_path, damage):
    transport = Transport(fx.real_messages())
    (tmp_path / "record.json").write_text(damage)
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert not (tmp_path / "request.json").exists()
    assert out["soc_write_refused"].endswith("cannot be read")
    ask(tmp_path, 70, at=NOW + 5400 - 60)
    driver(tmp_path, transport, now=NOW + 5400).read()
    assert transport.written == []


def test_a_missing_record_is_no_history(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    driver(tmp_path, transport).read()
    assert transport.written == [70]


def test_a_request_file_that_is_not_an_object_is_removed_and_refused(tmp_path):
    transport = Transport(fx.real_messages())
    (tmp_path / "request.json").write_text("[1, 2]")
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert not (tmp_path / "request.json").exists()
    assert "not readable" in out["soc_write_refused"]


def _cannot_keep(monkeypatch):
    def fail(path, value):
        raise OSError("disk full")
    monkeypatch.setattr(qinglan, "_write_json", fail)


def test_a_record_that_cannot_be_kept_means_no_write_and_no_lost_reading(
        tmp_path, capsys, monkeypatch):
    _cannot_keep(monkeypatch)
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert out["shunt_volts"] > 0
    assert "cannot be kept" in capsys.readouterr().err


def test_a_refusal_that_cannot_be_kept_does_not_lose_the_reading(
        tmp_path, monkeypatch):
    _cannot_keep(monkeypatch)
    transport = Transport(fx.real_messages())
    ask(tmp_path, 99)
    out = driver(tmp_path, transport).read()
    assert out["shunt_volts"] > 0


def test_a_missing_record_directory_is_made_and_the_write_goes_ahead(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    driver(tmp_path, transport,
           record=tmp_path / "new" / "record.json").read()
    assert transport.written == [70]


def test_a_decision_in_progress_elsewhere_blocks_a_second_write(tmp_path):
    import fcntl
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    held = os.open(str(tmp_path / "record.json.lock"),
                   os.O_RDONLY | os.O_CREAT, 0o644)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        out = driver(tmp_path, transport).read()
        assert transport.written == []
        assert out["shunt_volts"] > 0
        assert (tmp_path / "request.json").exists()
    finally:
        os.close(held)
    driver(tmp_path, transport).read()
    assert transport.written == [70]


def test_the_lock_is_released_after_a_failed_decision(tmp_path, monkeypatch):
    import fcntl
    _cannot_keep(monkeypatch)
    ask(tmp_path, 70)
    driver(tmp_path, Transport(fx.real_messages())).read()
    probe = os.open(str(tmp_path / "record.json.lock"), os.O_RDONLY)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe)


def test_a_directory_sync_failure_sends_nothing(tmp_path, monkeypatch):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 70)
    real = os.fsync
    calls = []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError("io error")
        return real(fd)
    monkeypatch.setattr(os, "fsync", fsync)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert out["shunt_volts"] > 0


def test_a_refusal_is_not_published_after_a_later_write(tmp_path):
    transport = Transport(fx.real_messages())
    ask(tmp_path, 99)
    driver(tmp_path, transport).read()
    ask(tmp_path, 70, at=NOW + 100 - 60)
    out = driver(tmp_path, transport, now=NOW + 100).read()
    assert "soc_write_refused" not in out
    assert out["soc_write_percent"] == 70.0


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

def echoing(percent=70):
    return radio(replies={
        **radio().replies,
        qinglan.WRITE_PREFIX: qinglan.soc_write_frame(ADDRESS, percent)})


def test_the_real_transport_writes_the_frame_and_reads_the_echo():
    client = echoing(70)
    assert transport_using(client).write(70) is True
    assert client.writes == [qinglan.soc_write_frame(ADDRESS, 70)]


def test_a_frame_the_shunt_does_not_echo_is_reported_unconfirmed():
    client = radio(replies={})
    assert transport_using(client, settle=0.01).write(70) is False
    assert client.writes == [qinglan.soc_write_frame(ADDRESS, 70)]


@pytest.mark.parametrize("percent", [101, 0, -5, 70.0, "70", None, True])
def test_the_real_transport_puts_nothing_but_a_state_of_charge_on_the_wire(
        percent):
    client = echoing()
    with pytest.raises(DriverError):
        transport_using(client).write(percent)
    assert client.writes == []


class LateFailure(fx.FakeClient):
    """A radio whose link fails after the write has gone out."""

    async def stop_notify(self, _uuid):
        raise RuntimeError("link dropped")


def test_a_failure_after_the_frame_was_sent_is_not_a_failure_to_send():
    client = LateFailure("C8:47:80:52:16:A9", 1.0, replies=echoing(70).replies)
    assert transport_using(client).write(70) is True


def test_a_failure_before_the_frame_is_sent_is_raised():
    class Down(fx.FakeClient):
        async def start_notify(self, _uuid, callback):
            raise RuntimeError("no link")
    client = Down("C8:47:80:52:16:A9", 1.0)
    with pytest.raises(DriverError):
        transport_using(client).write(70)
    assert client.writes == []


def test_a_request_is_served_end_to_end_through_the_real_transport(tmp_path):
    client = echoing(70)
    ask(tmp_path, 70)
    out = qinglan.QinlanDriver("shunt", {
        "address": "C8:47:80:52:16:A9",
        "soc_request_file": str(tmp_path / "request.json"),
        "soc_record_file": str(tmp_path / "record.json"),
        "client_factory": client, "settle": 0.01, "timeout": 5,
        "clock": lambda: NOW}, {}).read()
    assert client.writes[-1] == qinglan.soc_write_frame(ADDRESS, 70)
    assert all(w[0] != qinglan.WRITE_PREFIX for w in client.writes[:-1])
    assert record(tmp_path)["last_write_confirmed"] is True
    assert out["soc_write_percent"] == 70.0
    assert not (tmp_path / "request.json").exists()


def test_a_read_never_sends_the_write_prefix():
    client = radio()
    driver_ = qinglan.QinlanDriver("shunt", {
        "address": "C8:47:80:52:16:A9",
        "transport": transport_using(client)}, {})
    driver_.read()
    assert all(written[0] != qinglan.WRITE_PREFIX
               for written in client.writes)


def test_a_damaged_record_keeps_refusing_after_the_first_request(tmp_path):
    transport = Transport(fx.real_messages())
    (tmp_path / "record.json").write_text("{not json")
    ask(tmp_path, 70)
    driver(tmp_path, transport).read()
    ask(tmp_path, 70, at=NOW + 5400 - 60)
    driver(tmp_path, transport, now=NOW + 5400).read()
    assert transport.written == []


@pytest.mark.parametrize("body", [
    '{"last_write_at": NaN, "last_write_percent": NaN}',
    '{"last_write_at": Infinity}',
    '{"last_write_at": 1e400}',
    '{"last_write_at": 5.0, "last_write_percent": NaN}'])
def test_a_record_value_that_is_not_a_finite_number_is_not_published(
        tmp_path, body):
    transport = Transport(fx.real_messages())
    (tmp_path / "record.json").write_text(body)
    out = driver(tmp_path, transport).read()
    import math
    assert all(math.isfinite(v) for v in out.values()
               if isinstance(v, float))


def test_a_request_time_too_large_to_convert_is_refused_and_removed(tmp_path):
    transport = Transport(fx.real_messages())
    (tmp_path / "request.json").write_text(
        '{"percent": 70, "requested_at": %s}' % ("9" * 400))
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert not (tmp_path / "request.json").exists()
    assert "too old" in out["soc_write_refused"]


class Refuses(fx.FakeClient):
    """A radio whose write call fails with an error, so the frame was never
    handed over."""

    async def write_gatt_char(self, _uuid, data, response=True):
        if bytes(data)[:1] == bytes([qinglan.WRITE_PREFIX]):
            raise RuntimeError("not connected")
        return await fx.FakeClient.write_gatt_char(self, _uuid, data,
                                                   response)


def test_a_write_the_transport_refuses_is_not_sent():
    client = Refuses("C8:47:80:52:16:A9", 1.0)
    with pytest.raises(DriverError) as exc:
        transport_using(client).write(70)
    assert "nothing was sent" in str(exc.value)


def test_a_refused_write_keeps_the_request_and_leaves_no_attempt(tmp_path):
    """A refused write must not hold the next one off for twenty hours."""
    client = Refuses("C8:47:80:52:16:A9", 1.0, replies=radio().replies)
    ask(tmp_path, 70)
    out = qinglan.QinlanDriver("shunt", {
        "address": "C8:47:80:52:16:A9",
        "soc_request_file": str(tmp_path / "request.json"),
        "soc_record_file": str(tmp_path / "record.json"),
        "client_factory": client, "settle": 0.01, "timeout": 5,
        "clock": lambda: NOW}, {}).read()
    assert (tmp_path / "request.json").exists()
    assert "last_write_at" not in (record(tmp_path) or {})
    assert "soc_write_at" not in out


def test_a_write_still_in_flight_at_the_deadline_counts_as_sent():
    client = fx.FakeClient("C8:47:80:52:16:A9", 0.3, hang_on_write=True)
    transport = qinglan._BleakTransport(
        "C8:47:80:52:16:A9", ADDRESS, 0.3, 0.01, client)
    assert transport.write(70) is False
    assert client.writes == [qinglan.soc_write_frame(ADDRESS, 70)]


# -- a sync to full ----------------------------------------------------------

def full_bank(percent=92, volts=14.5, capacity=520.0):
    """A shunt that reads a charging voltage and `percent` full, with its
    remaining amp-hours consistent with that so the two figures agree."""
    return {
        qinglan.LIVE: fx.live_frame(
            volts=volts, amps=0.5, state_of_charge=percent,
            remaining_ah=capacity * percent / 100.0),
        qinglan.SETTINGS: fx.settings_frame(capacity_ah=capacity),
    }


def ask_sync(tmp_path, at=NOW - 60, **extra):
    request = dict({"percent": 100, "reason": "sync", "requested_at": at},
                   **extra)
    (tmp_path / "request.json").write_text(json.dumps(request))


def test_a_sync_raises_the_count_to_full_and_is_recorded(tmp_path):
    transport = Transport(full_bank())
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == [100]
    assert not (tmp_path / "request.json").exists()
    kept = record(tmp_path)
    assert kept["last_write_kind"] == "sync"
    assert kept["last_sync_at"] == NOW
    assert out["soc_write_percent"] == 100.0


@pytest.mark.parametrize("request_body, reason", [
    ({"percent": 99, "reason": "sync", "requested_at": NOW - 60},
     "names 100"),
    ({"percent": 100, "reason": "sync", "requested_at": NOW - 700},
     "too old"),
    ({"percent": 100, "reason": "sync"}, "missing its time"),
    ({"percent": 100.0, "reason": "sync", "requested_at": NOW - 60},
     "names 100"),
    ({"percent": True, "reason": "sync", "requested_at": NOW - 60},
     "names 100"),
])
def test_a_sync_that_breaks_a_rule_is_refused(tmp_path, request_body, reason):
    transport = Transport(full_bank())
    (tmp_path / "request.json").write_text(json.dumps(request_body))
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert not (tmp_path / "request.json").exists()
    assert reason in out["soc_write_refused"]


def test_a_sync_is_refused_when_the_shunt_does_not_read_a_charging_voltage(
        tmp_path):
    transport = Transport(full_bank(volts=13.2))
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "charging voltage" in out["soc_write_refused"]


def test_a_sync_is_refused_when_the_shunt_already_reads_full(tmp_path):
    transport = Transport(full_bank(percent=100))
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "only raises" in out["soc_write_refused"]


def test_a_sync_is_refused_when_it_would_raise_the_count_too_far(tmp_path):
    transport = Transport(full_bank(percent=50))
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "at most 40 points" in out["soc_write_refused"]


def test_a_sync_follows_a_lowering_write_without_waiting_twenty_hours(
        tmp_path):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(json.dumps({
        "last_write_at": NOW - 3600, "last_write_percent": 68,
        "last_write_kind": "lower", "last_lower_at": NOW - 3600}))
    ask_sync(tmp_path)
    driver(tmp_path, transport).read()
    assert transport.written == [100]
    kept = record(tmp_path)
    assert kept["last_lower_at"] == NOW - 3600
    assert kept["last_sync_at"] == NOW


def test_a_second_sync_waits_twenty_hours(tmp_path):
    transport = Transport(full_bank())
    ask_sync(tmp_path)
    driver(tmp_path, transport).read()
    ask_sync(tmp_path, at=NOW + 3600 - 60)
    out = driver(tmp_path, transport, now=NOW + 3600).read()
    assert transport.written == [100]
    assert "twenty hours" in out["soc_write_refused"]


def test_a_lowering_write_does_not_wait_for_the_gap_of_a_sync(tmp_path):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(json.dumps({
        "last_write_at": NOW - 3600, "last_write_percent": 100,
        "last_write_kind": "sync", "last_sync_at": NOW - 3600}))
    ask(tmp_path, 70)
    driver(tmp_path, transport).read()
    assert transport.written == [70]


def test_a_record_from_before_kinds_were_kept_counts_as_a_lowering_write(
        tmp_path):
    transport = Transport(fx.real_messages())
    (tmp_path / "record.json").write_text(json.dumps({
        "last_write_at": NOW - 3600, "last_write_percent": 68}))
    ask(tmp_path, 60)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "twenty hours" in out["soc_write_refused"]


@pytest.mark.parametrize("damage", [
    '{"last_sync_at": null}', '{"last_lower_at": "yesterday"}'])
def test_a_damaged_kind_time_cannot_vouch_for_the_twenty_hours(
        tmp_path, damage):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(damage)
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert out["soc_write_refused"].endswith("cannot be read")


def test_a_sync_keeps_the_gap_of_a_lowering_write_from_an_older_record(
        tmp_path):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(json.dumps({
        "last_write_at": NOW - 3600, "last_write_percent": 68}))
    ask_sync(tmp_path)
    driver(tmp_path, transport).read()
    ask(tmp_path, 70, at=NOW + 60 - 60)
    out = driver(tmp_path, transport, now=NOW + 60).read()
    assert transport.written == [100]
    assert "twenty hours" in out["soc_write_refused"]


def test_a_lowering_write_is_refused_within_its_own_gap_after_a_sync(
        tmp_path):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(json.dumps({
        "last_write_at": NOW - 600, "last_write_percent": 100,
        "last_write_kind": "sync", "last_sync_at": NOW - 600,
        "last_lower_at": NOW - 3600}))
    ask(tmp_path, 70)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "twenty hours" in out["soc_write_refused"]


def full_bank_amps(amps, **kwargs):
    messages = full_bank(**kwargs)
    messages[qinglan.LIVE] = fx.live_frame(
        volts=14.5, amps=abs(amps), charging=1 if amps > 0 else 0,
        state_of_charge=92, remaining_ah=478.4)
    return messages


@pytest.mark.parametrize("amps", [-20.0, 20.0])
def test_a_sync_is_refused_while_the_shunt_carries_a_large_current(
        tmp_path, amps):
    transport = Transport(full_bank_amps(amps))
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert "not a full bank" in out["soc_write_refused"]


def test_a_request_withdrawn_while_the_record_is_kept_sends_nothing(tmp_path):
    transport = Transport(full_bank())
    ask_sync(tmp_path)
    drv = driver(tmp_path, transport)
    keep = drv._keep

    def keep_then_withdraw(record):
        keep(record)
        (tmp_path / "request.json").unlink(missing_ok=True)
    drv._keep = keep_then_withdraw
    drv.read()
    assert transport.written == []
    assert "last_write_at" not in record(tmp_path)


def test_a_request_replaced_while_the_record_is_kept_sends_nothing(tmp_path):
    transport = Transport(full_bank())
    ask_sync(tmp_path)
    drv = driver(tmp_path, transport)
    keep = drv._keep

    def keep_then_replace(rec):
        keep(rec)
        ask_sync(tmp_path, at=NOW - 30)
    drv._keep = keep_then_replace
    drv.read()
    assert transport.written == []


@pytest.mark.parametrize("damage", [
    {"last_write_at": NOW - 60, "last_write_kind": "sync"},
    {"last_write_at": NOW - 60, "last_write_kind": "sync",
     "last_sync_at": NOW - 30 * 3600},
    {"last_write_at": NOW - 60, "last_write_kind": "lower"},
    {"last_write_at": NOW - 60, "last_write_kind": "other",
     "last_other_at": NOW - 60},
    {"last_write_kind": "sync"},
    {"last_write_kind": "sync", "last_lower_at": NOW - 60},
])
def test_a_record_that_names_a_kind_without_its_time_cannot_vouch(
        tmp_path, damage):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(json.dumps(damage))
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert out["soc_write_refused"].endswith("cannot be read")


def test_the_real_transport_sends_nothing_when_authorization_is_withdrawn():
    client = echoing()
    with pytest.raises(DriverError, match="withdrawn"):
        transport_using(client).write(100, authorize=lambda: False)
    assert client.writes == []


def test_the_real_transport_asks_for_authorization_after_the_link_is_up():
    order = []

    class Watching(fx.FakeClient):
        async def start_notify(self, uuid, callback):
            order.append("link up")
            return await super().start_notify(uuid, callback)

    client = Watching("C8:47:80:52:16:A9", 1.0, replies=echoing(70).replies)

    def authorize():
        order.append("asked")
        return True
    transport_using(client).write(70, authorize=authorize)
    assert order == ["link up", "asked"]


def test_a_request_withdrawn_while_the_link_comes_up_is_taken_back(tmp_path):
    transport = Transport(full_bank())
    ask_sync(tmp_path)
    drv = driver(tmp_path, transport)
    original = transport.write

    def withdraw_then_write(percent, authorize=None):
        (tmp_path / "request.json").unlink()
        return original(percent, authorize)
    transport.write = withdraw_then_write
    drv.read()
    assert transport.written == []
    assert "last_write_at" not in record(tmp_path)


@pytest.mark.parametrize("damage", [
    {"last_write_at": NOW - 60, "last_write_percent": 100},
    {"last_write_at": NOW - 60, "last_write_percent": 68,
     "last_write_kind": None},
])
def test_a_full_write_with_no_kind_and_a_null_kind_cannot_vouch(
        tmp_path, damage):
    transport = Transport(full_bank())
    (tmp_path / "record.json").write_text(json.dumps(damage))
    ask_sync(tmp_path)
    out = driver(tmp_path, transport).read()
    assert transport.written == []
    assert out["soc_write_refused"].endswith("cannot be read")

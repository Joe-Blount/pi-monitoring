"""The absorption time manager: the target, the request and the off switch."""

import json
import os
import stat
import time

import pytest

from monitoring.control import absorption, files
from monitoring.control.absorption import LONG, SHORT
from monitoring.drivers import vedirect

HOUR = 3600.0
NOW = 1_000_000.0
BOOT = "boot-a"


@pytest.fixture(autouse=True)
def this_boot(monkeypatch):
    """A boot id for every request, on a machine whose kernel gives none."""
    monkeypatch.setattr(files, "boot_id", lambda: BOOT)


def decide(soc, due=False, previous=None, last=None, now=NOW, settings=None):
    return absorption.decide(soc, due, now, last, settings, previous)


# -- the rule ---------------------------------------------------------------

@pytest.mark.parametrize("soc,due,target", [
    (50.0, False, LONG), (97.9, False, LONG), (98.0, False, SHORT),
    (100.0, False, SHORT), (99.0, True, LONG), (10.0, True, LONG)])
def test_with_no_target_before_the_rule_alone_decides(soc, due, target):
    decision = decide(soc, due)
    assert decision.target == target
    assert decision.hours == {LONG: 8.0, SHORT: 2.0}[target]
    assert decision.change is True


def test_a_top_balance_due_is_long_whatever_the_charge():
    decision = decide(100.0, True, previous=SHORT)
    assert (decision.target, decision.change) == (LONG, True)
    assert "top balance" in decision.reason


@pytest.mark.parametrize("previous,soc,target", [
    (SHORT, 95.0, SHORT), (SHORT, 97.9, SHORT), (SHORT, 94.9, LONG),
    (LONG, 95.0, LONG), (LONG, 97.9, LONG), (LONG, 98.0, SHORT)])
def test_inside_the_band_the_target_stays_as_it_is(previous, soc, target):
    decision = decide(soc, previous=previous)
    assert decision.target == target
    assert decision.change is (target != previous)


def test_the_target_fed_back_changes_nothing():
    first = decide(99.0)
    again = decide(99.0, previous=first.target, last=NOW, now=NOW + 60)
    assert (again.target, again.change) == (SHORT, False)


@pytest.mark.parametrize("soc", [None, float("nan"), float("inf"), True,
                                 "99", -1.0, 100.5, 10 ** 400])
def test_no_state_of_charge_reading_changes_nothing(soc):
    decision = decide(soc, previous=SHORT)
    assert (decision.target, decision.hours, decision.change) == (
        SHORT, 2.0, False)
    assert "no state of charge" in decision.reason


@pytest.mark.parametrize("due", [None, 0, 1, "yes"])
def test_no_balance_reading_changes_nothing(due):
    decision = decide(50.0, due, previous=SHORT)
    assert (decision.target, decision.change) == (SHORT, False)
    assert "no top balance" in decision.reason


def test_no_reading_and_no_target_gives_no_target():
    decision = decide(None)
    assert (decision.target, decision.hours, decision.change) == (
        None, None, False)


def test_a_previous_target_that_is_not_known_counts_as_none():
    assert decide(50.0, previous="sideways").change is True


# -- the hold between changes -----------------------------------------------

@pytest.mark.parametrize("since,change", [(5.9 * HOUR, False),
                                          (6.0 * HOUR, True),
                                          (30 * HOUR, True)])
def test_the_target_changes_at_most_once_in_six_hours(since, change):
    decision = decide(99.0, previous=LONG, last=NOW - since)
    assert decision.change is change
    assert decision.target == (SHORT if change else LONG)
    if not change:
        assert "at most once in 6 h" in decision.reason


def test_a_clock_earlier_than_the_last_change_holds_the_target():
    decision = decide(99.0, previous=LONG, last=NOW + HOUR)
    assert (decision.target, decision.change) == (LONG, False)


def test_a_change_with_no_last_change_known_is_not_held():
    assert decide(99.0, previous=LONG, last=None).change is True


@pytest.mark.parametrize("now,last", [
    (float("nan"), None), (float("inf"), None), (None, None), ("1", None),
    (NOW, float("nan")), (NOW, float("-inf")), (NOW, "0")])
def test_a_clock_that_cannot_be_read_changes_nothing(now, last):
    decision = decide(99.0, previous=LONG, last=last, now=now)
    assert (decision.target, decision.change) == (LONG, False)
    assert "clock" in decision.reason


def _run(socs, step, previous=None):
    """Feed one reading every `step` seconds. Returns when the target
    changed, and the target at the end."""
    last = None
    changed = []
    for index, soc in enumerate(socs):
        now = NOW + index * step
        decision = decide(soc, previous=previous, last=last, now=now)
        if decision.change:
            changed.append(now)
            last = now
        previous = decision.target
    return changed, previous


def test_a_charge_hovering_at_the_short_threshold_flips_the_target_once():
    socs = [97.6, 98.1] * 144                     # two days, ten minutes apart
    changed, target = _run(socs, 600.0, previous=LONG)
    assert (len(changed), target) == (1, SHORT)


def test_a_charge_swinging_across_the_band_changes_six_hours_apart():
    socs = [90.0, 99.0] * 144                     # two days, ten minutes apart
    changed, _ = _run(socs, 600.0)
    assert len(changed) > 4
    assert all(later - earlier >= 6 * HOUR
               for earlier, later in zip(changed, changed[1:]))


# -- settings ---------------------------------------------------------------

def test_the_settings_choose_the_hours_and_the_thresholds():
    settings = {"long_hours": 9.5, "short_hours": 1.5,
                "long_below_pct": 90, "short_at_pct": 99}
    assert decide(50.0, settings=settings).hours == 9.5
    assert decide(99.0, settings=settings).hours == 1.5
    assert decide(98.5, settings=settings).target == LONG
    assert decide(91.0, previous=SHORT, settings=settings).target == SHORT


@pytest.mark.parametrize("settings", [
    {"long_hours": 12.0}, {"short_hours": 0.5}, {"long_hours": "8"},
    {"short_hours": 9.0, "long_hours": 8.0},
    {"long_below_pct": 99.0, "short_at_pct": 98.0},
    {"short_at_pct": 101.0}, {"min_change_seconds": -1},
    {"long_hours": float("nan")}, {"float_voltage": 13.5}])
def test_settings_the_collector_would_refuse_are_refused(settings):
    with pytest.raises(ValueError):
        absorption.resolve_settings(settings)


def test_the_defaults_are_eight_and_two_hours():
    spec = absorption.resolve_settings()
    assert (spec["long_hours"], spec["short_hours"]) == (8.0, 2.0)
    assert (spec["long_below_pct"], spec["short_at_pct"]) == (95.0, 98.0)
    assert spec["min_change_seconds"] == 6 * HOUR


# -- the request ------------------------------------------------------------

def test_a_request_is_one_the_collector_reads_as_asked(tmp_path):
    path = tmp_path / "request.json"
    absorption.write_request(str(path), 8.0, 7, now=12.5, boot="3f2a")
    content = json.loads(path.read_text())
    assert content == {"id": 7, "absorption_time_hours": 8.0,
                       "boot_id": "3f2a", "monotonic": 12.5}
    assert vedirect.parse_request(content) == (7, 800, None)
    assert vedirect.request_age(content, "3f2a", 18.5) == 6.0
    assert vedirect.request_age(content, "4e1b", 18.5) is None
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert os.listdir(tmp_path) == ["request.json"]


def test_a_request_is_stamped_with_the_boot_and_the_clock_the_collector_reads(
        tmp_path):
    """The collector cannot import the controller's files module, so it
    reads the boot id and the monotonic clock itself. They must be the same
    file and the same clock, or no request would ever be fresh."""
    path = tmp_path / "request.json"
    absorption.write_request(str(path), 8.0, 7)
    content = json.loads(path.read_text())
    assert content["boot_id"] == BOOT
    assert vedirect.BOOT_ID_PATH == files.BOOT_ID_PATH
    age = vedirect.request_age(content, BOOT, vedirect.monotonic())
    assert 0.0 <= age < 5.0


def test_no_request_is_written_where_the_kernel_gives_no_boot_id(
        tmp_path, monkeypatch):
    monkeypatch.setattr(files, "boot_id", lambda: None)
    path = tmp_path / "request.json"
    with pytest.raises(ValueError, match="boot id"):
        absorption.write_request(str(path), 8.0, 1)
    assert not path.exists()


@pytest.mark.parametrize("stamp", [
    "wall clock", "far ahead", -1.0, 4e9 + 1, float("nan"), "12"])
def test_a_stamp_not_from_the_monotonic_clock_is_not_written(tmp_path,
                                                             stamp):
    now = {"wall clock": time.time(),
           "far ahead": files.monotonic() + 60}.get(stamp, stamp)
    path = tmp_path / "request.json"
    with pytest.raises(ValueError):
        absorption.write_request(str(path), 8.0, 1, now=now)
    assert not path.exists()


def test_a_stamp_just_read_from_the_monotonic_clock_is_written(tmp_path):
    path = tmp_path / "request.json"
    absorption.write_request(str(path), 8.0, 1, now=files.monotonic())
    assert path.exists()


def test_a_request_and_the_switch_are_synced_and_readable(tmp_path,
                                                          monkeypatch):
    """Both are synced, the directory too, so neither is lost to a power
    cut, and both are readable by the collector."""
    calls = []
    real = files.write_json

    def watching(path, data, **options):
        calls.append(options)
        real(path, data, **options)

    monkeypatch.setattr(files, "write_json", watching)
    absorption.write_request(str(tmp_path / "request.json"), 8.0, 1)
    absorption.write_enabled(str(tmp_path / "absorption.json"), False,
                             str(tmp_path / "request.json"))
    assert calls == [{"mode": 0o644, "durable": True}] * 2


def test_a_request_replaces_the_one_before(tmp_path):
    path = tmp_path / "request.json"
    absorption.write_request(str(path), 8.0, 1, now=10.0)
    absorption.write_request(str(path), 2, 2, now=20.0)
    assert json.loads(path.read_text()) == {
        "id": 2, "absorption_time_hours": 2.0, "boot_id": BOOT,
        "monotonic": 20.0}


@pytest.mark.parametrize("hours,next_id", [
    (0.5, 1), (10.5, 1), (float("nan"), 1), ("8", 1), (True, 1), (None, 1),
    (8.0, -1), (8.0, 1.0), (8.0, True), (8.0, "1"), (8.0, 2 ** 60)])
def test_a_request_the_collector_would_not_take_is_not_written(
        tmp_path, hours, next_id):
    path = tmp_path / "request.json"
    with pytest.raises(ValueError):
        absorption.write_request(str(path), hours, next_id)
    assert not path.exists()


# -- the off switch ---------------------------------------------------------

def test_a_missing_switch_file_is_enabled(tmp_path):
    assert absorption.read_enabled(str(tmp_path / "absorption.json")) is True


@pytest.mark.parametrize("enabled", [True, False])
def test_the_switch_reads_back_what_was_written(tmp_path, enabled):
    path = tmp_path / "absorption.json"
    absorption.write_enabled(str(path), enabled,
                             str(tmp_path / "request.json"))
    assert absorption.read_enabled(str(path)) is enabled
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644


@pytest.mark.parametrize("enabled,kept", [(False, False), (True, True)])
def test_turning_the_manager_off_withdraws_a_waiting_request(tmp_path,
                                                             enabled, kept):
    request = tmp_path / "request.json"
    absorption.write_request(str(request), 8.0, 1)
    absorption.write_enabled(str(tmp_path / "absorption.json"), enabled,
                             str(request))
    assert request.exists() is kept


@pytest.mark.parametrize("enabled", [0, 1, None, "off", "false"])
def test_the_switch_takes_only_true_or_false(tmp_path, enabled):
    request = tmp_path / "request.json"
    absorption.write_request(str(request), 8.0, 1)
    path = tmp_path / "absorption.json"
    with pytest.raises(TypeError):
        absorption.write_enabled(str(path), enabled, str(request))
    assert not path.exists()
    assert request.exists()


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"enabled": 1}',
                                  '{"enabled": "yes"}', "{}",
                                  "[" * 2000 + "]" * 2000])
def test_a_damaged_switch_file_is_disabled(tmp_path, text):
    path = tmp_path / "absorption.json"
    path.write_text(text)
    assert absorption.read_enabled(str(path)) is False


def test_a_switch_file_that_cannot_be_read_is_disabled(tmp_path):
    path = tmp_path / "absorption.json"
    path.mkdir()
    assert absorption.read_enabled(str(path)) is False


def test_off_is_written_before_the_request_is_removed(tmp_path, monkeypatch):
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    absorption.write_enabled(str(switch), True, str(request))
    absorption.write_request(str(request), 8.0, 1)
    seen = []
    real = os.remove

    def watching(path):
        seen.append(absorption.read_enabled(str(switch)))
        real(path)

    monkeypatch.setattr(absorption.os, "remove", watching)
    absorption.write_enabled(str(switch), False, str(request))
    assert seen == [False]
    assert not request.exists()


@pytest.mark.parametrize("switch_text,stands", [
    (None, True), ('{"enabled": true}', True), ('{"enabled": false}', False),
    ("{", False)])
def test_a_request_is_left_only_while_the_manager_is_on(tmp_path,
                                                        switch_text, stands):
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    if switch_text is not None:
        switch.write_text(switch_text)
    assert absorption.write_request_unless_off(
        str(request), 8.0, 1, str(switch)) is stands
    assert request.exists() is stands


def test_a_pass_with_the_manager_off_writes_nothing_and_clears_a_request(
        tmp_path, monkeypatch):
    """A request left by a removal that failed is cleared, and the card is
    not written."""
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    absorption.write_request(str(request), 8.0, 1)
    switch.write_text('{"enabled": false}')

    def no_write(*args, **kwargs):
        raise AssertionError("a request was written with the manager off")

    monkeypatch.setattr(absorption, "write_request", no_write)
    assert absorption.write_request_unless_off(
        str(request), 8.0, 2, str(switch)) is False
    assert not request.exists()


def test_off_removes_the_request_when_the_switch_cannot_be_written(
        tmp_path, monkeypatch):
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    absorption.write_request(str(request), 8.0, 1)

    def full_card(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(files, "write_json", full_card)
    with pytest.raises(OSError):
        absorption.write_enabled(str(switch), False, str(request))
    assert not request.exists()


def test_a_request_off_could_not_remove_is_cleared_by_the_next_pass(
        tmp_path, monkeypatch):
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    absorption.write_request(str(request), 8.0, 1)
    real = os.remove
    failures = []

    def failing_once(path):
        if not failures:
            failures.append(path)
            raise OSError(5, "the removal fails once")
        real(path)

    monkeypatch.setattr(absorption.os, "remove", failing_once)
    with pytest.raises(OSError):
        absorption.write_enabled(str(switch), False, str(request))
    assert absorption.read_enabled(str(switch)) is False
    assert request.exists()
    assert absorption.write_request_unless_off(
        str(request), 8.0, 2, str(switch)) is False
    assert not request.exists()


def _same_file_spellings(tmp_path):
    folder = tmp_path / "state"
    folder.mkdir()
    (tmp_path / "linked").symlink_to(folder)
    plain = str(folder / "absorption.json")
    return [(plain, plain),
            (plain, str(folder / ".." / "state" / "absorption.json")),
            (plain, str(tmp_path / "linked" / "absorption.json"))]


def test_a_request_and_a_switch_in_one_file_are_refused(tmp_path):
    for request, switch in _same_file_spellings(tmp_path):
        with pytest.raises(ValueError, match="both"):
            absorption.write_request_unless_off(request, 8.0, 1, switch)
        with pytest.raises(ValueError, match="both"):
            absorption.write_enabled(switch, False, request)
        assert not os.path.exists(request)


@pytest.mark.parametrize("request_body,record_body,expected", [
    (None, None, 0),
    ({"id": 7, "absorption_time_hours": 8.0}, None, 8),
    (None, {"handled": 9, "id": 12, "result": -1.0}, 13),
    ({"id": 3}, {"handled": 9, "id": 9, "result": 1.0}, 10),
    (None, {"id": 5, "result": 0.0}, 6),
    (None, {"handled": None, "id": -1, "result": -1.0}, 0),
    ({"id": True}, {"handled": "9", "id": 2.0}, 0),
    ({"id": 2 ** 60}, {"handled": 4}, 5),
    ("{", "[1, 2]", 0)])
def test_the_next_request_id_is_above_every_id_in_either_file(
        tmp_path, request_body, record_body, expected):
    request = tmp_path / "request.json"
    record = tmp_path / "record.json"
    for path, body in ((request, request_body), (record, record_body)):
        if body is not None:
            path.write_text(body if isinstance(body, str)
                            else json.dumps(body))
    assert absorption.next_request_id(str(request), str(record)) == expected


def test_no_request_id_is_left_after_the_last_one(tmp_path):
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"handled": vedirect.MAX_REQUEST_ID,
                                  "id": vedirect.MAX_REQUEST_ID,
                                  "result": 1.0}))
    with pytest.raises(ValueError, match="no request id is left"):
        absorption.next_request_id(str(tmp_path / "request.json"),
                                   str(record))


def test_a_switch_turned_off_during_the_write_removes_the_request(
        tmp_path, monkeypatch):
    """Off lands after the switch was read and before the request is on
    the card. The second read finds it, and the request goes."""
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    real = absorption.write_request

    def then_off(*args, **kwargs):
        real(*args, **kwargs)
        files.write_json(str(switch), {"enabled": False})

    monkeypatch.setattr(absorption, "write_request", then_off)
    assert absorption.write_request_unless_off(
        str(request), 8.0, 1, str(switch)) is False
    assert not request.exists()


#: The moments of a controller pass: before the first read of the switch,
#: before the request is written, before the second read, and after.
PASS_POINTS = 4


@pytest.mark.parametrize("off_at,remove_at", [
    (off, remove) for off in range(PASS_POINTS)
    for remove in range(off, PASS_POINTS)])
def test_no_order_of_off_and_a_controller_pass_leaves_a_request(
        tmp_path, monkeypatch, off_at, remove_at):
    """Turning off writes the switch and then removes the request. Each of
    the two lands at some moment of a pass, and whatever the moments, no
    request stands once both are done."""
    switch = tmp_path / "absorption.json"
    request = tmp_path / "request.json"
    done = {"off": False, "remove": False}

    def turning_off(point):
        if not done["off"] and point >= off_at:
            done["off"] = True
            files.write_json(str(switch), {"enabled": False})
        if done["off"] and not done["remove"] and point >= remove_at:
            done["remove"] = True
            if request.exists():
                os.remove(request)

    reads = iter([0, 2])
    real_read, real_write = absorption.read_enabled, absorption.write_request

    def reading(path):
        turning_off(next(reads))
        return real_read(path)

    def writing(*args, **kwargs):
        turning_off(1)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(absorption, "read_enabled", reading)
    monkeypatch.setattr(absorption, "write_request", writing)
    absorption.write_request_unless_off(str(request), 8.0, 1, str(switch))
    turning_off(PASS_POINTS - 1)
    assert done == {"off": True, "remove": True}
    assert not request.exists()

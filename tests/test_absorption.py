"""The absorption time manager: the target, the request and the off switch."""

import json
import os
import stat

import pytest

from monitoring.control import absorption
from monitoring.control.absorption import LONG, SHORT
from monitoring.drivers import vedirect

HOUR = 3600.0
NOW = 1_000_000.0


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
    absorption.write_request(str(path), 8.0, 7)
    assert json.loads(path.read_text()) == {"id": 7,
                                            "absorption_time_hours": 8.0}
    assert vedirect.parse_request(json.loads(path.read_text())) == (
        7, 800, None)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert os.listdir(tmp_path) == ["request.json"]


def test_a_request_replaces_the_one_before(tmp_path):
    path = tmp_path / "request.json"
    absorption.write_request(str(path), 8.0, 1)
    absorption.write_request(str(path), 2, 2)
    assert json.loads(path.read_text()) == {"id": 2,
                                            "absorption_time_hours": 2.0}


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

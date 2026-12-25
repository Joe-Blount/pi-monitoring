"""Top balance: the hold, the due rule, the record on the card, and the push
that holds load back until the pack gets there."""

import copy
import datetime
import functools
import itertools
import json
import os
import pathlib
import stat

import pytest
import yaml

from monitoring import config, drivers
from monitoring.control import (balance, clock, decide, files, loop, override,
                                relay, spec, sun)
from monitoring.control.spec import SpecError
from tests.test_control_loop import BOOT, LOCATION, ZONE, FakeDevice

REPO = pathlib.Path(__file__).resolve().parent.parent
DOWNSTAIRS = str(REPO / "sites" / "blind1" / "downstairs.yaml")

DAY = 86400.0
HOUR = 3600.0

#: The tracker's block as spec.load_balance gives it.
SPEC = {"device": "bms",
        "cell_max": {"device": "bms", "field": "cell_max_volts"},
        "cell_spread": {"device": "bms", "field": "cell_spread_volts"},
        "top_volts": 3.50, "spread_below": 0.010, "hold": 2 * HOUR,
        "stale_after": 600.0, "push": None}

#: A wall time on a trusted clock, as epoch seconds.
WALL = 1_800_000_000.0


def cells(high=3.52, spread=0.004, taken=None, age=1.0, soc=80.0,
          cell_min=3.40):
    """The pack's reading. `taken` is the monotonic moment it was taken."""
    record = {"fields": {"cell_max_volts": high, "cell_spread_volts": spread,
                         "state_of_charge_pct": soc,
                         "cell_min_volts": cell_min},
              "age_seconds": age}
    if taken is not None:
        record["taken_at"] = taken
    return {"bms": record}


def tracker(last=None):
    return balance.Tracker(SPEC, last)


def run(track, start, stop, step=60.0, reading=None, wall=WALL):
    """Passes from `start` to `stop` on the monotonic clock, one fresh
    reading each. Returns the moments the hold completed."""
    reached = []
    mono = start
    while mono <= stop:
        readings = (reading or (lambda at: cells(taken=at)))(mono)
        track.observe(mono, None if wall is None else wall + mono, readings)
        if track.reached:
            reached.append(mono)
        mono += step
    return reached


# -- the due rule --------------------------------------------------------------

def test_a_balance_is_due_fifteen_days_after_the_last():
    assert balance.BALANCE_INTERVAL_DAYS == 15


@pytest.mark.parametrize("since, due", [
    (0.0, False), (14 * DAY, False), (15 * DAY - 1, False), (15 * DAY, False),
    (15 * DAY + 1, True), (40 * DAY, True)])
def test_a_balance_is_due_only_once_more_than_fifteen_days_have_passed(
        since, due):
    assert balance.balance_due(WALL, WALL + since) is due


@pytest.mark.parametrize("last", [None, float("nan"), float("inf"), "x",
                                  True])
def test_a_balance_is_due_when_none_is_recorded(last):
    assert balance.balance_due(last, WALL) is True


# -- the hold ------------------------------------------------------------------

def test_a_passing_reading_starts_the_hold():
    track = tracker()
    track.observe(0.0, WALL, cells(taken=0.0))
    assert track.met and track.holding
    assert track.remaining() == SPEC["hold"]
    assert not track.reached and track.last is None


def test_the_hold_completes_after_two_hours_of_passing_readings():
    track = tracker()
    assert run(track, 0.0, 3 * HOUR) == [2 * HOUR]
    assert track.last == WALL + 2 * HOUR
    assert track.remaining() == 0.0


def test_one_run_of_passing_readings_records_one_balance():
    track = tracker()
    run(track, 0.0, 2 * HOUR)
    first = track.last
    assert run(track, 2 * HOUR + 60, 8 * HOUR) == []
    assert track.last == first


def test_a_failing_reading_starts_the_hold_again():
    def reading(at):
        if at == HOUR:
            return cells(high=3.49, taken=at)
        return cells(taken=at)
    track = tracker()
    assert run(track, 0.0, 4 * HOUR, reading=reading) == [HOUR + 60 + 2 * HOUR]


def test_a_spread_too_wide_starts_the_hold_again():
    def reading(at):
        return cells(spread=0.010 if at == HOUR else 0.004, taken=at)
    track = tracker()
    assert run(track, 0.0, 4 * HOUR, reading=reading) == [HOUR + 60 + 2 * HOUR]


def test_the_cells_pass_at_the_top_volts_and_fail_at_the_spread_limit():
    track = tracker()
    track.observe(0.0, WALL, cells(high=3.50, spread=0.0099, taken=0.0))
    assert track.met
    track.observe(60.0, WALL + 60, cells(high=3.50, spread=0.010, taken=60.0))
    assert not track.met and not track.holding


def test_a_missing_reading_neither_counts_nor_starts_the_hold_again():
    """A short gap leaves the hold as it was, and the hold is measured
    between the readings themselves."""
    def reading(at):
        return {} if HOUR <= at < HOUR + 300 else cells(taken=at)
    track = tracker()
    assert run(track, 0.0, 3 * HOUR, reading=reading) == [2 * HOUR]


def test_a_reading_with_a_field_missing_neither_counts_nor_restarts():
    def reading(at):
        out = cells(taken=at)
        if HOUR <= at < HOUR + 300:
            del out["bms"]["fields"]["cell_spread_volts"]
        return out
    track = tracker()
    assert run(track, 0.0, 3 * HOUR, reading=reading) == [2 * HOUR]


def test_a_gap_longer_than_the_stale_limit_starts_the_hold_again():
    gap = SPEC["stale_after"] + 300

    def reading(at):
        return {} if HOUR < at < HOUR + gap else cells(taken=at)
    track = tracker()
    reached = run(track, 0.0, 5 * HOUR, reading=reading)
    first_back = min(at for at in range(0, int(5 * HOUR), 60)
                     if at >= HOUR + gap)
    assert reached == [first_back + 2 * HOUR]


def test_the_hold_starts_again_while_the_gap_is_still_open():
    """Nothing vouches for the cells across a long gap, so the timer shows
    no hold while it lasts, not a hold about to complete."""
    track = tracker()
    run(track, 0.0, HOUR)
    track.observe(HOUR + SPEC["stale_after"] + 60, WALL, {})
    assert not track.holding and track.remaining() == 0.0


def test_a_stale_reading_does_not_count():
    track = tracker()
    track.observe(0.0, WALL, cells(taken=0.0, age=SPEC["stale_after"] + 1))
    assert not track.met and not track.holding
    assert "balance_cell_max_volts" not in track.fields(WALL)


def test_one_reading_seen_on_many_passes_counts_once():
    """The hold completes on readings, not on passes. One reading read
    over and over is not two hours of cells at the top."""
    track = tracker()
    for mono in range(0, int(3 * HOUR), 10):
        track.observe(float(mono), WALL + mono, cells(taken=0.0, age=1.0))
        assert not track.reached
    assert track.last is None


def test_a_reading_without_a_stamp_is_placed_by_its_age():
    track = tracker()
    for mono in range(0, int(2 * HOUR) + 60, 60):
        track.observe(float(mono), WALL + mono, cells(age=5.0))
    assert track.last == WALL + 2 * HOUR


def test_an_untrusted_clock_times_nothing_and_records_nothing():
    track = tracker()
    assert run(track, 0.0, 3 * HOUR, wall=None) == []
    assert track.last is None and not track.holding
    assert track.met, "the cells are still judged, for the dashboard"


def test_the_hold_starts_afresh_once_the_clock_is_trusted_again():
    track = tracker()
    run(track, 0.0, HOUR)
    track.observe(HOUR + 60, None, cells(taken=HOUR + 60))
    assert run(track, HOUR + 120, 4 * HOUR) == [HOUR + 120 + 2 * HOUR]


def test_the_hold_comes_back_from_its_snapshot():
    track = tracker()
    run(track, 0.0, HOUR)
    again = tracker()
    again.restore(json.loads(json.dumps(track.snapshot())))
    assert again.holding and again.remaining() == track.remaining()
    assert run(again, HOUR + 60, 3 * HOUR) == [2 * HOUR]


@pytest.mark.parametrize("held", [
    None, "x", {"since": 10.0}, {"since": 10.0, "seen": 5.0},
    {"since": "a", "seen": 20.0}])
def test_a_snapshot_that_does_not_hold_together_starts_afresh(held):
    track = tracker()
    track.restore(held)
    assert not track.holding


def test_a_reading_after_a_gap_with_no_pass_between_starts_the_hold_again():
    """Nothing vouches for the cells across the gap, even when no pass
    looked during it."""
    track = tracker()
    run(track, 0.0, 1.5 * HOUR)
    back = 1.5 * HOUR + SPEC["stale_after"] + 60
    track.observe(back, WALL + back, cells(taken=back))
    assert track.holding and track.remaining() == SPEC["hold"]
    assert run(track, back + 60, back + 3 * HOUR) == [back + 2 * HOUR]


def test_a_completed_hold_comes_back_when_its_balance_is_on_the_card():
    track = tracker()
    run(track, 0.0, 2 * HOUR)
    again = tracker(last=track.last)
    again.restore(json.loads(json.dumps(track.snapshot())))
    assert again.standing and not again.holding
    assert run(again, 2 * HOUR + 60, 6 * HOUR) == []
    assert again.last == WALL + 2 * HOUR


@pytest.mark.parametrize("card", [None, WALL - 20 * DAY])
def test_a_completed_hold_whose_balance_missed_the_card_starts_again(card):
    track = tracker(last=card)
    run(track, 0.0, 2 * HOUR)
    again = tracker(last=card)
    again.restore(json.loads(json.dumps(track.snapshot())))
    assert not again.standing and not again.holding
    start = 2 * HOUR + 60
    assert run(again, start, start + 3 * HOUR) == [start + 2 * HOUR]
    assert again.last == WALL + start + 2 * HOUR


def test_a_standing_hold_records_a_balance_again_when_asked():
    track = tracker()
    assert track.renew(WALL) is False and track.last is None
    run(track, 0.0, 2 * HOUR)
    assert track.standing
    assert track.renew(WALL + 3 * HOUR) is True
    assert track.last == WALL + 3 * HOUR
    later = 2 * HOUR + 60
    track.observe(later, WALL + later, cells(high=3.40, taken=later))
    assert not track.standing
    assert track.renew(WALL + 4 * HOUR) is False
    assert track.last == WALL + 3 * HOUR


def test_a_hold_seen_on_an_untrusted_clock_no_longer_stands():
    track = tracker()
    run(track, 0.0, 2 * HOUR)
    track.observe(2 * HOUR + 60, None, cells(taken=2 * HOUR + 60))
    assert not track.standing


# -- what the tracker publishes ------------------------------------------------

def test_with_none_recorded_a_balance_is_due_and_no_time_is_published():
    track = tracker()
    track.observe(0.0, WALL, cells(taken=0.0))
    fields = track.fields(WALL)
    assert "last_balance_time" not in fields
    assert "balance_days_since" not in fields
    assert fields["balance_due"] == 1.0
    assert fields["balance_target_met"] == 1.0
    assert fields["hold_remaining_s"] == SPEC["hold"]
    assert fields["balance_cell_max_volts"] == 3.52
    assert fields["balance_cell_spread_volts"] == 0.004


def test_the_days_since_and_whether_one_is_due_follow_the_wall_clock():
    track = tracker(last=WALL)
    track.observe(0.0, WALL + 16 * DAY, cells(high=3.40, taken=0.0))
    fields = track.fields(WALL + 16 * DAY)
    assert fields["last_balance_time"] == WALL
    assert fields["balance_days_since"] == pytest.approx(16.0)
    assert fields["balance_due"] == 1.0
    assert fields["balance_target_met"] == 0.0
    assert fields["hold_remaining_s"] == 0.0


def test_on_an_untrusted_clock_the_days_and_the_due_flag_are_left_out():
    track = tracker(last=WALL)
    track.observe(0.0, None, cells(taken=0.0))
    fields = track.fields(None)
    assert fields["last_balance_time"] == WALL
    assert "balance_days_since" not in fields
    assert "balance_due" not in fields


def test_with_no_reading_the_cells_are_left_out():
    track = tracker()
    track.observe(0.0, WALL, {})
    fields = track.fields(WALL)
    assert "balance_cell_max_volts" not in fields
    assert "balance_cell_spread_volts" not in fields
    assert fields["balance_target_met"] == 0.0


def test_the_days_since_are_never_below_zero():
    track = tracker(last=WALL + DAY)
    track.observe(0.0, WALL, {})
    assert track.fields(WALL)["balance_days_since"] == 0.0


def test_a_completed_hold_is_told_apart_from_no_hold():
    track = tracker()
    track.observe(0.0, WALL, {})
    fields = track.fields(WALL)
    assert (fields["hold_remaining_s"], fields["balance_hold_done"]) == (
        0.0, 0.0)
    run(track, 60.0, 60.0 + 2 * HOUR)
    fields = track.fields(WALL)
    assert (fields["hold_remaining_s"], fields["balance_hold_done"]) == (
        0.0, 1.0)


# -- where a push stands -------------------------------------------------------

PUSHED = {"started_epoch": WALL, "expires_epoch": WALL + 5 * DAY}


@pytest.mark.parametrize("stored", [
    None, {}, {"started_epoch": WALL},
    {"started_epoch": WALL, "expires_epoch": WALL},
    {"started_epoch": WALL, "expires_epoch": float("nan")},
    {"started_epoch": True, "expires_epoch": WALL + 1}, "push"])
def test_a_push_that_does_not_hold_together_is_none(stored):
    assert balance.push_entry(stored) is None
    assert balance.push_status(stored, None, WALL, True, 5 * DAY)[0] == (
        balance.NONE)


def test_a_push_runs_until_its_end():
    longest = 5 * DAY
    assert balance.push_status(PUSHED, None, WALL + longest - 1, True,
                               longest) == (balance.RUNNING, WALL + longest)
    assert balance.push_status(PUSHED, None, WALL + longest, True,
                               longest)[0] == balance.EXPIRED


def test_a_push_ends_at_a_top_balance_recorded_after_it_started():
    assert balance.push_status(PUSHED, WALL + HOUR, WALL + 2 * HOUR, True,
                               5 * DAY)[0] == balance.REACHED
    assert balance.push_status(PUSHED, WALL - 1, WALL + 2 * HOUR, True,
                               5 * DAY)[0] == balance.RUNNING


def test_a_push_ends_at_a_top_balance_recorded_at_its_start():
    assert balance.push_status(PUSHED, WALL, WALL + 60, True,
                               5 * DAY)[0] == balance.REACHED


def test_on_an_untrusted_clock_a_push_is_not_expired():
    assert balance.push_status(PUSHED, None, WALL + 30 * DAY, False,
                               5 * DAY)[0] == balance.RUNNING


def test_a_push_ahead_of_a_stepped_back_clock_counts_from_when_it_was_found():
    longest = 5 * DAY
    found = WALL - 2 * DAY
    assert balance.push_status(PUSHED, None, found + longest - 1, True,
                               longest, since=found) == (
        balance.RUNNING, found + longest)
    assert balance.push_status(PUSHED, None, found + longest, True,
                               longest, since=found)[0] == balance.EXPIRED
    assert balance.push_status(PUSHED, found + HOUR, found + 2 * HOUR, True,
                               longest, since=found)[0] == balance.REACHED
    # Found after the start, which cannot be a step back, it changes nothing.
    assert balance.push_status(PUSHED, None, WALL + DAY, True, longest,
                               since=WALL + HOUR)[1] == WALL + longest


def test_a_push_expires_once_the_clock_has_been_untrusted_for_its_longest():
    longest = 5 * DAY
    assert balance.push_status(PUSHED, None, WALL, False, longest,
                               untrusted_for=longest - 1)[0] == (
        balance.RUNNING)
    assert balance.push_status(PUSHED, None, WALL, False, longest,
                               untrusted_for=longest)[0] == balance.EXPIRED
    # A trusted clock judges the end time, not the untrusted time.
    assert balance.push_status(PUSHED, None, WALL + 60, True, longest,
                               untrusted_for=longest)[0] == balance.RUNNING


def test_a_push_never_runs_longer_than_the_longest_however_it_was_written():
    stored = {"started_epoch": WALL, "expires_epoch": WALL + 60 * DAY}
    state, end = balance.push_status(stored, None, WALL + 6 * DAY, True,
                                     5 * DAY)
    assert (state, end) == (balance.EXPIRED, WALL + 5 * DAY)


def test_the_push_fields_name_its_end_and_the_hours_left():
    fields = balance.push_fields(balance.RUNNING, WALL + 10 * HOUR, WALL, True)
    assert fields == {"push_active": 1.0, "push_ends_at": WALL + 10 * HOUR,
                      "push_hours_left": 10.0}
    assert balance.push_fields(balance.RUNNING, WALL + HOUR, WALL, False) == {
        "push_active": 1.0, "push_ends_at": WALL + HOUR}
    for state in (balance.NONE, balance.EXPIRED, balance.REACHED):
        assert balance.push_fields(state, WALL, WALL, True) == {
            "push_active": 0.0}


# -- the node file's block -----------------------------------------------------

RUNG = {"source": {"device": "bms", "field": "state_of_charge_pct"},
        "stale_after": "10m", "release_margin_pct": 15,
        "enter_after_readings": 1, "restore_dwell": "10m",
        "floor": {"sources": [{"device": "bms", "field": "cell_min_volts",
                               "shed_below": 3.15, "restore_above": 3.25}]}}
DAWN_AND_DUSK = {"type": "solar", "on_windows": [
    {"from": ["sunrise", "-1h"], "to": ["sunrise", "2h"]},
    {"from": ["sunset", "-2h"], "to": ["sunset", "1h"]}]}


def _branch(pin, tiers, **extra):
    load = {"type": "dc_branch", "enabled": True, "control_pin": pin,
            "polarity": "energize_to_shed", "min_run": "10m",
            "min_off": "30m", "shed_ladder": dict(RUNG, tiers=tiers)}
    load.update(extra)
    return load


#: The three camera branches the push holds back, shaped as the downstairs
#: node file has them.
LOADS = {
    "cameras_near": _branch(27, [
        {"below_pct": 50, "schedule": {"type": "clock", "on_from": "05:00",
                                       "on_to": "22:00"}},
        {"below_pct": 25, "schedule": DAWN_AND_DUSK},
        {"below_pct": 10, "schedule": {"type": "never"}}]),
    "cameras_far": _branch(23, [
        {"below_pct": 60, "schedule": {"type": "clock", "on_from": "05:05",
                                       "on_to": "22:00"}},
        {"below_pct": 40, "schedule": DAWN_AND_DUSK},
        {"below_pct": 20, "schedule": {"type": "never"}}]),
    "nvr": _branch(10, [{"below_pct": 5, "schedule": {"type": "never"}}],
                   auto_off={"follows": ["cameras_near", "cameras_far"],
                             "min_gap": "2h", "lead": "2m"}),
}

BLOCK = {
    "sources": {"cell_max": {"device": "bms", "field": "cell_max_volts"},
                "cell_spread": {"device": "bms",
                                "field": "cell_spread_volts"}},
    "push": {"limit": {"cameras_near": "dawn and dusk",
                       "cameras_far": "off"},
             "auto_off": ["nvr"]},
}


class Node:
    def __init__(self, block=BLOCK, loads=None, guard=None,
                 devices=("bms", "shunt")):
        self.devices = [FakeDevice(name) for name in devices]
        self.control = {"loads": copy.deepcopy(loads or LOADS),
                        "relay_trigger": "high"}
        if block is not None:
            self.control["balance"] = copy.deepcopy(block)
        if guard is not None:
            self.control["guard"] = guard
        self.battery = {}


def load_block(block=BLOCK, **node):
    built = Node(block, **node)
    return spec.load_balance(built, spec.load_control(built))


def test_a_node_with_no_balance_block_tracks_nothing():
    assert load_block(None) is None


def test_the_block_defaults_to_the_agreed_figures():
    parsed = load_block()
    assert parsed["top_volts"] == 3.50
    assert parsed["spread_below"] == 0.010
    assert parsed["hold"] == 2 * HOUR
    assert parsed["stale_after"] == 600.0
    assert parsed["device"] == "bms"
    push = parsed["push"]
    assert push["longest"] == 5 * DAY
    assert push["limit"]["cameras_far"] == {"level": None, "words": "Off"}
    assert push["limit"]["cameras_near"]["level"] == 2
    assert push["limit"]["cameras_near"]["words"].startswith(
        "Dawn and dusk only")
    assert push["auto_off"] == ["nvr"]


def test_the_defaults_are_named_constants():
    assert (balance.TOP_VOLTS, balance.SPREAD_BELOW, balance.HOLD_SECONDS,
            balance.STALE_AFTER_SECONDS, balance.PUSH_SECONDS) == (
        3.50, 0.010, 2 * HOUR, 600.0, 5 * DAY)


def test_the_figures_can_be_set():
    block = dict(BLOCK, top_volts=3.45, spread_below=0.02, hold="90m",
                 stale_after="5m")
    block["push"] = dict(BLOCK["push"], longest="3d")
    parsed = load_block(block)
    assert (parsed["top_volts"], parsed["spread_below"], parsed["hold"],
            parsed["stale_after"], parsed["push"]["longest"]) == (
        3.45, 0.02, 5400.0, 300.0, 3 * DAY)


def _changed(**changes):
    block = copy.deepcopy(BLOCK)
    for key, value in changes.items():
        if value is None:
            block.pop(key, None)
        else:
            block[key] = value
    return block


@pytest.mark.parametrize("block, words", [
    (_changed(sources=None), "sources"),
    (_changed(extra=1), "extra"),
    (_changed(sources={"cell_max": {"device": "bms",
                                    "field": "cell_max_volts"}}),
     "cell_spread"),
    (_changed(sources={"cell_max": {"device": "bms", "field": "cell_max_volts"},
                       "cell_spread": {"device": "shunt",
                                       "field": "cell_spread_volts"}}),
     "one device"),
    (_changed(sources={"cell_max": {"device": "ghost", "field": "x"},
                       "cell_spread": {"device": "ghost", "field": "y"}}),
     "ghost"),
    (_changed(top_volts=35), "top_volts"),
    (_changed(top_volts="high"), "top_volts"),
    (_changed(spread_below=0), "spread_below"),
    (_changed(spread_below=10), "spread_below"),
    (_changed(hold="0s"), "hold"),
    (_changed(stale_after="3h"), "shorter than hold"),
    (_changed(push={"limit": {"cameras_near": "sometimes"}}), "sometimes"),
    (_changed(push={"limit": {"heater": "off"}}), "heater"),
    (_changed(push={"limit": {"cameras_far": False}}), "quotes"),
    (_changed(push={"auto_off": ["cameras_near"]}), "auto_off"),
    (_changed(push={"auto_off": ["nvr", "nvr"]}), "more than once"),
    (_changed(push={}), "holds nothing back"),
    (_changed(push={"limit": {"cameras_far": "off"}, "longest": "8d"}),
     "longest"),
    (_changed(push={"limit": {"cameras_far": "off"}, "when": "now"}),
     "when"),
])
def test_a_block_that_cannot_be_read_is_refused(block, words):
    with pytest.raises(SpecError) as raised:
        load_block(block)
    assert words in str(raised.value)


def test_a_push_may_last_as_long_as_the_guard_lets_a_shed_override_last():
    guard = {"sources": {"pack_soc": {"device": "bms",
                                      "field": "state_of_charge_pct"}},
             "stale_after": "3m", "limit_below_pct": 15,
             "block_below_pct": 10, "rearm_pct": 20, "brief": "5m",
             "brief_cooldown": "1h", "max_duration": "12h",
             "max_shed_duration": "3d"}
    with pytest.raises(SpecError):
        load_block(guard=guard)
    block = _changed(push=dict(BLOCK["push"], longest="3d"))
    assert load_block(block, guard=guard)["push"]["longest"] == 3 * DAY


def test_the_downstairs_block_reads_as_agreed():
    node = config.load(DOWNSTAIRS,
                       known_drivers=drivers.names())
    parsed = spec.load_balance(node, spec.load_control(node))
    assert (parsed["top_volts"], parsed["spread_below"], parsed["hold"]) == (
        3.50, 0.010, 2 * HOUR)
    assert parsed["cell_max"] == {"device": "bms", "field": "cell_max_volts"}
    assert parsed["cell_spread"] == {"device": "bms",
                                     "field": "cell_spread_volts"}
    push = parsed["push"]
    assert push["longest"] == 5 * DAY
    assert push["limit"]["cameras_far"]["level"] is None
    assert push["limit"]["cameras_near"]["words"].startswith(
        "Dawn and dusk only")
    assert push["auto_off"] == ["nvr"]
    # The stale limit is the one the ladders give the pack.
    ladders = {load["shed_ladder"]["stale_after"]
               for load in spec.load_control(node).values()
               if load.get("shed_ladder")
               and load["shed_ladder"]["source"]["device"] == "bms"}
    assert ladders == {parsed["stale_after"]}


def test_the_pack_publishes_the_fields_the_downstairs_block_reads():
    from tests.test_node_files import known_driver_fields
    node = config.load(DOWNSTAIRS,
                       known_drivers=drivers.names())
    parsed = spec.load_balance(node, spec.load_control(node))
    jbd = set(known_driver_fields()["jbd"])
    assert {parsed["cell_max"]["field"], parsed["cell_spread"]["field"]} <= jbd


# -- the record on the card ----------------------------------------------------

def test_a_missing_record_reads_as_none_recorded(tmp_path):
    assert files.read_balance(str(tmp_path / "nothing.json")) == {
        "last_balance_time": None}


@pytest.mark.parametrize("body", [
    "{ broken", "[]", '{"last_balance_time": "yesterday"}',
    '{"last_balance_time": true}', '{"last_balance_time": NaN}',
    '{"last_balance_time": Infinity}', '{}'])
def test_a_damaged_record_reads_as_none_recorded(tmp_path, body):
    path = tmp_path / "top-balance.json"
    path.write_text(body)
    assert files.read_balance(str(path)) == {"last_balance_time": None}


def test_the_record_round_trips(tmp_path):
    path = str(tmp_path / "top-balance.json")
    files.write_balance(WALL, path)
    assert files.read_balance(path) == {"last_balance_time": WALL}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644


def test_the_record_lives_beside_the_latches():
    assert os.path.dirname(files.BALANCE) == os.path.dirname(files.LATCHES)


def test_the_record_is_written_durably(tmp_path, monkeypatch):
    synced = []
    real = files.os.fsync

    def spy(descriptor):
        synced.append(descriptor)
        real(descriptor)
    monkeypatch.setattr(files.os, "fsync", spy)
    files.write_json(str(tmp_path / "plain.json"), {"x": 1})
    plain = len(synced)
    files.write_balance(WALL, str(tmp_path / "top-balance.json"))
    assert len(synced) == 2 * plain + 1


# -- the push in the switches file ---------------------------------------------

def test_the_switches_are_written_durably(tmp_path, monkeypatch):
    """The push and a force off are both kept across a power cut."""
    synced = []
    real = files.os.fsync

    def spy(descriptor):
        synced.append(descriptor)
        real(descriptor)
    monkeypatch.setattr(files.os, "fsync", spy)
    files.write_json(str(tmp_path / "plain.json"), {"x": 1})
    plain = len(synced)
    files.write_switches({"loads": {}, "balance_push": PUSHED},
                         str(tmp_path / "switches.json"))
    assert len(synced) == 2 * plain + 1


def test_a_stored_push_round_trips_through_the_switches_file(tmp_path):
    path = str(tmp_path / "switches.json")
    files.write_switches({"loads": {}, "balance_push": PUSHED}, path)
    assert files.read_switches(path)["balance_push"] == PUSHED


def test_switches_with_no_push_write_none(tmp_path):
    path = tmp_path / "switches.json"
    files.write_switches({"loads": {}}, str(path))
    assert "balance_push" not in json.loads(path.read_text())
    assert files.read_switches(str(path))["balance_push"] is None


def test_a_damaged_push_reads_as_none(tmp_path):
    path = tmp_path / "switches.json"
    path.write_text(json.dumps({"loads": {}, "balance_push": {
        "started_epoch": "soon"}}))
    assert files.read_switches(str(path))["balance_push"] is None


def test_starting_a_push_twice_keeps_the_first_end(tmp_path):
    path = str(tmp_path / "switches.json")
    first = override.start_push(WALL, 5 * DAY, path=path)
    again = override.start_push(WALL + HOUR, 5 * DAY, path=path)
    assert again == first == {"started_epoch": WALL,
                              "expires_epoch": WALL + 5 * DAY}


@pytest.mark.parametrize("now, last", [
    (WALL + 5 * DAY, None), (WALL + HOUR, WALL + 30.0)])
def test_starting_a_push_replaces_one_that_has_ended(tmp_path, now, last):
    path = str(tmp_path / "switches.json")
    override.start_push(WALL, 5 * DAY, path=path)
    held = override.start_push(now, 5 * DAY, path=path,
                               last_balance_time=last)
    assert held == {"started_epoch": now, "expires_epoch": now + 5 * DAY}


def test_stopping_a_push_says_whether_one_ran(tmp_path):
    path = str(tmp_path / "switches.json")
    assert override.stop_push(path=path) is False
    override.start_push(WALL, 5 * DAY, path=path)
    assert override.stop_push(path=path) is True
    assert files.read_switches(path)["balance_push"] is None


def test_a_push_is_ended_only_if_it_is_the_one_read(tmp_path):
    path = str(tmp_path / "switches.json")
    override.start_push(WALL, 5 * DAY, path=path)
    seen = files.read_switches(path)["balance_push"]
    override.stop_push(path=path)
    override.start_push(WALL + DAY, 5 * DAY, path=path)
    assert override.end_push_if_unchanged(seen, path=path) is True
    assert files.read_switches(path)["balance_push"]["started_epoch"] == (
        WALL + DAY)
    held = files.read_switches(path)["balance_push"]
    assert override.end_push_if_unchanged(held, path=path) is True
    assert files.read_switches(path)["balance_push"] is None


def test_ending_a_push_leaves_a_file_it_cannot_read(tmp_path):
    path = tmp_path / "switches.json"
    path.write_text("{ broken")
    assert override.end_push_if_unchanged(PUSHED, path=str(path)) is False
    assert path.read_text() == "{ broken"


def test_every_other_change_to_the_switches_keeps_the_push(tmp_path):
    path = str(tmp_path / "switches.json")
    override.start_push(WALL, 5 * DAY, path=path)
    changes = [
        lambda: override.force("cameras_far", "on", WALL - 1, path=path),
        lambda: override.hold_level("cameras_near", 2, WALL + HOUR,
                                    path=path),
        lambda: override.clear("cameras_near", path=path),
        lambda: override.force("cameras_near", "off", WALL + HOUR,
                               path=path),
        lambda: override.clear_if_unchanged(
            files.read_switches(path)["loads"], path=path),
        lambda: override.clear_lockout("pump", WALL, path=path),
        lambda: override.set_shedding(False, path=path),
        lambda: override.set_auto_off("nvr", True, path=path),
        lambda: override.clear_all(path=path),
        lambda: override.prune_expired(WALL, path=path),
    ]
    for change in changes:
        change()
        assert files.read_switches(path)["balance_push"] == PUSHED


# -- the push in the decision --------------------------------------------------

@functools.lru_cache(maxsize=None)
def _suns(when):
    out = []
    for offset in (-1, 0, 1):
        day = when.date() + datetime.timedelta(days=offset)
        rise, _, set_ = sun.events(day, LOCATION["latitude"],
                                   LOCATION["longitude"], ZONE)
        out.append({"sunrise": rise, "sunset": set_})
    return out


SPECS = spec.load_control(Node())
PUSH = load_block()["push"]
AHEAD = 4102444800.0

#: Every kind of operator override a push may be laid over.
OPERATOR = [
    None,
    {"force": "on", "expires_epoch": AHEAD},
    {"force": "off", "expires_epoch": AHEAD},
    {"force": "on", "expires_epoch": 1.0},
] + [{"force": "level", "level": level, "bound": bound,
      "expires_epoch": AHEAD}
     for level in (1, 2, 3) for bound in ("exactly", "at_least", "at_most")]

#: The battery's level for every load, as a state of charge. At 8% the
#: cameras have latched every tier and the recorder none.
CHARGES = (90.0, 45.0, 30.0, 15.0, 8.0, 3.0)

#: The hours of the day the decision is asked about.
HOURS = (3, 6, 12, 19, 23)


@functools.lru_cache(maxsize=None)
def _latched(soc, hour, trusted, cell):
    """The state a charge latches, as one pass leaves it with nothing
    commanded yet. One reading is enough to latch a tier here."""
    when = datetime.datetime(2026, 6, 21, hour, 0, tzinfo=ZONE)
    _, state = decide.decide(when, 1000.0, trusted,
                             cells(soc=soc, cell_min=cell, taken=1000.0),
                             {"loads": {}}, SPECS, {},
                             _suns(when) if trusted else [])
    return {name: {key: value for key, value in held.items()
                   if key in ("latched", "floor_latched", "floor_latched_by")}
            for name, held in state.items()}


def _decide(switches, soc, hour, trusted, prior=None, push=None,
            blocked=False, cell=3.40, minute=0):
    when = datetime.datetime(2026, 6, 21, hour, minute, tzinfo=ZONE)
    readings = cells(soc=soc, cell_min=cell, taken=1000.0)
    state = copy.deepcopy(_latched(soc, hour, trusted, cell))
    if prior:
        for name, held in prior.items():
            state[name].update(held)
    decisions, _ = decide.decide(
        when, 1000.0, trusted, readings, switches, SPECS, state,
        _suns(when) if trusted else [], blocked=blocked, push=push)
    return decisions


def _limits(end=AHEAD):
    return balance.push_limits(PUSH, end)


#: The load's record before the pass: none, just switched off, and just
#: switched on, so the minimum off and run times are in play.
PRIORS = (None, {"commanded": False, "since": 900.0,
                 "commanded_by_floor": False},
          {"commanded": True, "since": 900.0, "commanded_by_floor": False})


@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.parametrize("shedding", [True, False])
def test_a_push_never_runs_a_load_the_rules_without_it_keep_off(
        trusted, shedding):
    """Over every operator override, charge, hour, clock, shedding switch
    and timer: a load the push holds back is never on with the push when it
    is off without it."""
    for entry, soc, hour, prior, auto, blocked in itertools.product(
            OPERATOR, CHARGES, HOURS, PRIORS, (False, True), (False, True)):
        loads = {} if entry is None else {
            "cameras_near": entry, "cameras_far": entry}
        switches = {"shedding_enabled": shedding, "loads": loads,
                    "auto_off": {"nvr": True} if auto else {}}
        priors = None if prior is None else {
            name: dict(prior) for name in ("cameras_near", "cameras_far",
                                           "nvr")}
        without = _decide(switches, soc, hour, trusted, priors,
                          blocked=blocked)
        pushed = _decide(switches, soc, hour, trusted, priors,
                         push=_limits(), blocked=blocked)
        for name in ("cameras_near", "cameras_far", "nvr"):
            assert pushed[name].connected <= without[name].connected, (
                name, entry, soc, hour, prior, auto, blocked,
                pushed[name].reason, without[name].reason)


def test_a_push_keeps_the_far_cameras_off():
    decisions = _decide({"loads": {}}, 90.0, 12, True, push=_limits())
    far = decisions["cameras_far"]
    assert not far.connected
    assert far.reason == "kept off by the push to top balance"
    assert far.reason_code == decide.OVERRIDE


def test_a_push_holds_the_near_cameras_to_dawn_and_dusk():
    midday = _decide({"loads": {}}, 90.0, 12, True, push=_limits())
    assert not midday["cameras_near"].connected
    assert midday["cameras_near"].reason.startswith(
        "limited to Dawn and dusk only")
    assert midday["cameras_near"].reason.endswith(
        "by the push to top balance")
    dawn = _decide({"loads": {}}, 90.0, 6, True, push=_limits())
    assert dawn["cameras_near"].connected


def test_a_push_turns_auto_off_on_for_the_recorder():
    without = _decide({"loads": {}, "auto_off": {}}, 90.0, 12, True)
    assert without["nvr"].connected
    pushed = _decide({"loads": {}, "auto_off": {}}, 90.0, 12, True,
                     push=_limits())
    assert not pushed["nvr"].connected
    assert pushed["nvr"].reason_code == decide.AUTO_OFF


def test_an_operators_own_force_off_is_kept_under_a_push():
    switches = {"loads": {"cameras_near": {"force": "off",
                                           "expires_epoch": AHEAD}}}
    decisions = _decide(switches, 90.0, 6, True, push=_limits())
    assert not decisions["cameras_near"].connected
    assert decisions["cameras_near"].reason == "forced off by an operator"


@pytest.mark.parametrize("name", ["cameras_far", "cameras_near"])
def test_a_short_force_on_runs_a_load_the_push_limits(name):
    switches = {"loads": {name: {"force": "on", "short": True,
                                 "expires_epoch": AHEAD}}}
    decisions = _decide(switches, 90.0, 12, True, push=_limits())
    assert decisions[name].connected
    assert decisions[name].reason == "forced on by an operator"


def test_a_force_on_that_is_not_short_is_limited_by_the_push():
    switches = {"loads": {"cameras_far": {"force": "on",
                                          "expires_epoch": AHEAD}}}
    decisions = _decide(switches, 90.0, 12, True, push=_limits())
    assert not decisions["cameras_far"].connected


def test_a_short_force_on_keeps_the_recorder_on_under_a_push():
    switches = {"loads": {"cameras_far": {"force": "on", "short": True,
                                          "expires_epoch": AHEAD}},
                "auto_off": {}}
    decisions = _decide(switches, 90.0, 12, True, push=_limits())
    assert decisions["nvr"].connected, decisions["nvr"].reason


def test_a_short_force_on_does_not_pass_the_floor():
    switches = {"loads": {"cameras_far": {"force": "on", "short": True,
                                          "expires_epoch": AHEAD}}}
    decisions = _decide(switches, 90.0, 12, True, push=_limits(), cell=3.00)
    assert not decisions["cameras_far"].connected


def test_a_push_limits_a_load_again_when_its_short_force_on_ends():
    switches = {"loads": {"cameras_far": {"force": "on", "short": True,
                                          "expires_epoch": 1.0}}}
    decisions = _decide(switches, 90.0, 12, True, push=_limits())
    assert not decisions["cameras_far"].connected


def test_a_force_on_is_short_only_when_marked_and_in_force():
    entry = {"force": "on", "short": True, "expires_epoch": 100.0}
    assert balance.is_short(entry, 99.0)
    assert not balance.is_short(entry, 100.0)
    assert not balance.is_short(dict(entry, force="off"), 99.0)
    assert not balance.is_short({"force": "on", "expires_epoch": 100.0}, 99.0)
    assert not balance.is_short(None, 99.0)
    assert not balance.cuts(None, entry)
    assert balance.cuts(None, {"force": "on", "expires_epoch": 100.0})


def test_a_push_does_not_get_a_load_past_its_minimum_off_time():
    """At dawn the push lets the near cameras run, but a branch switched off
    a minute ago waits out its off time, as it would with no push."""
    prior = {"cameras_near": {"commanded": False, "since": 940.0,
                              "commanded_by_floor": False}}
    decisions = _decide({"loads": {}}, 45.0, 6, True, prior=prior,
                        push=_limits())
    assert not decisions["cameras_near"].connected
    assert decisions["cameras_near"].reason_code == decide.HELD_BY_TIMER


def test_a_push_gets_a_load_off_inside_its_minimum_run_time():
    prior = {"cameras_far": {"commanded": True, "since": 990.0,
                             "commanded_by_floor": False}}
    decisions = _decide({"loads": {}}, 90.0, 12, True, prior=prior,
                        push=_limits())
    assert not decisions["cameras_far"].connected


def test_the_floor_still_wins_under_a_push():
    decisions = _decide({"loads": {}}, 90.0, 6, True, push=_limits(),
                        cell=3.00)
    assert all(not decisions[name].connected for name in decisions)
    assert decisions["cameras_near"].reason_code == decide.FLOOR


def test_on_an_untrusted_clock_a_push_still_keeps_a_load_off():
    decisions = _decide({"loads": {}}, 90.0, 12, False, push=_limits())
    assert not decisions["cameras_far"].connected
    assert decisions["cameras_far"].reason == (
        "kept off by the push to top balance")


@pytest.mark.parametrize("held", [
    {"force": "off"},
    {"force": "level", "level": 3, "bound": "at_most"},
    {"force": "level", "level": 3, "bound": "exactly"}])
def test_the_recorder_stays_off_when_a_camera_override_ends_under_a_push(
        held):
    """An operator holds the near cameras off until 16:00 while the push
    runs. After 16:00 the push still keeps them off until dusk, so the
    recorder neither comes on before the override ends nor goes off again
    after it."""
    ends = datetime.datetime(2026, 6, 21, 16, 0, tzinfo=ZONE).timestamp()
    switches = {"loads": {"cameras_near": dict(held, expires_epoch=ends)},
                "auto_off": {}}
    for hour, minute in ((15, 0), (15, 58), (16, 8)):
        decisions = _decide(switches, 90.0, hour, True, push=_limits(),
                            minute=minute)
        assert not decisions["cameras_near"].connected
        assert not decisions["cameras_far"].connected
        assert decisions["nvr"].reason_code == decide.AUTO_OFF, (
            hour, minute, decisions["nvr"].reason)


def test_the_hours_a_push_gives_the_recorder_end_with_the_push():
    """A push that ends at 13:00 holds nothing after it, so the recorder
    comes back the lead before the cameras do."""
    ends = datetime.datetime(2026, 6, 21, 13, 0, tzinfo=ZONE).timestamp()
    noon = _decide({"loads": {}, "auto_off": {}}, 90.0, 12, True,
                   push=_limits(ends))
    assert noon["nvr"].reason.endswith("until 12:58")
    back = _decide({"loads": {}, "auto_off": {}}, 90.0, 12, True,
                   push=_limits(ends), minute=59)
    assert back["nvr"].connected, back["nvr"].reason


def test_the_recorder_stays_on_while_cameras_forced_on_run_under_a_push():
    """The near cameras are forced on, the battery has latched all three of
    their tiers, and it is dawn. The push lets them run, so the recorder
    that follows them stays on."""
    switches = {"loads": {"cameras_near": {"force": "on",
                                           "expires_epoch": AHEAD}},
                "auto_off": {}}
    decisions = _decide(switches, 8.0, 6, True, push=_limits())
    assert decisions["cameras_near"].tier == 3
    assert decisions["cameras_near"].connected
    assert not decisions["cameras_far"].connected
    assert decisions["nvr"].connected, decisions["nvr"].reason


@pytest.mark.parametrize("shedding", [True, False])
def test_under_a_push_the_recorder_is_never_off_while_a_camera_runs(shedding):
    """Over every operator override, charge and hour, with no timer in play:
    auto off under the push keeps the recorder off only while every camera
    it follows is off."""
    for entry, soc, hour in itertools.product(OPERATOR, CHARGES, HOURS):
        loads = {} if entry is None else {
            "cameras_near": entry, "cameras_far": entry}
        switches = {"shedding_enabled": shedding, "loads": loads,
                    "auto_off": {}}
        decisions = _decide(switches, soc, hour, True, push=_limits())
        running = [name for name in ("cameras_near", "cameras_far")
                   if decisions[name].connected]
        if running:
            assert decisions["nvr"].reason_code != decide.AUTO_OFF, (
                entry, soc, hour, running, decisions["nvr"].reason)


# -- the push and the hold in the loop -----------------------------------------

NOON = datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE)


class World:
    """A loop's clocks, readings and files, under the test's control."""

    def __init__(self, tmp_path, at=NOON, trusted=True, block=BLOCK):
        self.tmp = tmp_path
        self.now = at
        self.mono = 1000.0
        self.trusted = trusted
        self.block = block
        self.readings = cells(taken=self.mono)
        self.published = {}
        self.switches = str(tmp_path / "switches.json")
        self.record = str(tmp_path / "top-balance.json")
        self.boot = BOOT
        self.write_balance = files.write_balance
        self.end_push = None

    def _end_push(self, seen):
        if self.end_push is not None:
            return self.end_push(seen)
        return override.end_push_if_unchanged(seen, path=self.switches)

    def machine(self):
        relays = {name: relay.Pretend(load["control_pin"],
                                      relay.ENERGIZE_TO_SHED, relay.HIGH)
                  for name, load in LOADS.items()}

        def publish(_path, document):
            self.published.clear()
            self.published.update(document)
        return loop.Loop(
            Node(self.block), LOCATION, ZONE, relays=relays,
            now=lambda: self.now, monotonic=lambda: self.mono,
            trust=lambda high_water=None: clock.Trust(self.trusted,
                                                      "under test"),
            readings=lambda: self.readings,
            switches=lambda: files.read_switches(self.switches),
            state_path=str(self.tmp / "state.json"),
            published_path=str(self.tmp / "published.json"),
            high_water_path=str(self.tmp / "hw.json"),
            publish=publish, boot=self.boot,
            prune=lambda now: override.prune_expired(now, path=self.switches),
            drop=lambda seen: override.clear_if_unchanged(
                seen, path=self.switches),
            restore_shedding=lambda: override.set_shedding(
                True, path=self.switches),
            balance_path=self.record, end_push=self._end_push)

    def advance(self, seconds, reading=True, **fields):
        self.now += datetime.timedelta(seconds=seconds)
        self.mono += seconds
        if reading:
            self.readings = cells(taken=self.mono, **fields)

    @property
    def fields(self):
        return self.published["fields"]

    def stored_push(self):
        return files.read_switches(self.switches)["balance_push"]

    def start(self):
        return override.start_push(self.now.timestamp(), 5 * DAY,
                                   path=self.switches)


def passes(world, machine, seconds, step=60.0, **fields):
    decisions = None
    for _ in range(int(seconds // step)):
        world.advance(step, **fields)
        decisions = machine.once()
    return decisions


def test_the_loop_records_a_top_balance_and_writes_it_once(tmp_path,
                                                          monkeypatch):
    world = World(tmp_path)
    writes = []
    real = files.write_balance

    def counted(last, path=None):
        writes.append(last)
        real(last, path)
    monkeypatch.setattr(files, "write_balance", counted)
    machine = world.machine()
    machine.once()
    assert world.fields["hold_remaining_s"] == 2 * HOUR
    assert world.fields["balance_due"] == 1.0
    assert "last_balance_time" not in world.fields
    passes(world, machine, 2 * HOUR)
    reached = NOON.timestamp() + 2 * HOUR
    assert files.read_balance(world.record) == {"last_balance_time": reached}
    passes(world, machine, HOUR)
    assert writes == [reached]
    assert world.fields["last_balance_time"] == reached
    assert world.fields["balance_due"] == 0.0
    assert world.fields["balance_days_since"] == pytest.approx(
        1 / 24.0, abs=1e-3)
    assert world.fields["hold_remaining_s"] == 0.0


def test_the_loop_publishes_only_the_fields_it_names():
    assert set(balance.PUBLISHED_FIELDS) == {
        "last_balance_time", "balance_days_since", "balance_due",
        "balance_target_met", "hold_remaining_s", "balance_hold_done",
        "balance_cell_max_volts", "balance_cell_spread_volts", "push_active",
        "push_ends_at", "push_hours_left"}


def test_every_published_balance_field_is_named(tmp_path):
    world = World(tmp_path)
    files.write_balance(NOON.timestamp() - DAY, world.record)
    world.start()
    machine = world.machine()
    machine.once()
    fields = world.fields
    named = {key for key in fields if key.startswith(("balance", "push",
                                                      "hold", "last_bal"))}
    assert named == set(balance.PUBLISHED_FIELDS)


def test_a_node_with_no_balance_block_publishes_no_balance_field(tmp_path):
    world = World(tmp_path, block=None)
    world.machine().once()
    assert not set(world.fields) & set(balance.PUBLISHED_FIELDS)


def test_the_last_balance_comes_back_from_the_card(tmp_path):
    world = World(tmp_path)
    files.write_balance(NOON.timestamp() - 20 * DAY, world.record)
    world.machine().once()
    assert world.fields["last_balance_time"] == NOON.timestamp() - 20 * DAY
    assert world.fields["balance_due"] == 1.0
    assert world.fields["balance_days_since"] == pytest.approx(20.0)


def test_a_record_that_cannot_be_written_is_reported_once_and_tried_again(
        tmp_path, monkeypatch, capsys):
    world = World(tmp_path)
    failing = {"on": True}
    real = files.write_balance

    def flaky(last, path=None):
        if failing["on"]:
            raise OSError("card is read only")
        real(last, path)
    monkeypatch.setattr(files, "write_balance", flaky)
    machine = world.machine()
    machine.once()
    passes(world, machine, 2 * HOUR + 60 * 5)
    assert capsys.readouterr().err.count("last top balance") == 1
    assert files.read_balance(world.record)["last_balance_time"] is None
    failing["on"] = False
    passes(world, machine, 60)
    assert files.read_balance(world.record)["last_balance_time"] == (
        NOON.timestamp() + 2 * HOUR)


def test_a_push_holds_the_loads_back_while_it_runs(tmp_path):
    world = World(tmp_path)
    world.start()
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    decisions = machine.once()
    assert not decisions["cameras_far"].connected
    assert not decisions["cameras_near"].connected
    assert not decisions["nvr"].connected
    assert world.fields["push_active"] == 1.0
    assert world.fields["push_ends_at"] == NOON.timestamp() + 5 * DAY
    assert world.fields["push_hours_left"] == pytest.approx(120.0)


def test_a_push_ends_at_top_balance_and_the_loads_come_back(tmp_path):
    world = World(tmp_path)
    world.start()
    machine = world.machine()
    machine.once()
    passes(world, machine, 2 * HOUR - 60)
    assert world.stored_push() is not None
    decisions = passes(world, machine, 60)
    assert world.fields["push_active"] == 0.0
    assert world.stored_push() is None
    assert files.read_balance(world.record)["last_balance_time"] == (
        NOON.timestamp() + 2 * HOUR)
    assert decisions["cameras_far"].connected
    assert decisions["cameras_far"].reason_code != decide.OVERRIDE


def test_a_push_is_taken_out_only_once_its_balance_is_on_the_card(
        tmp_path, monkeypatch):
    """Until the balance reaches the card, the stored push is what tells a
    restart that one was asked for."""
    world = World(tmp_path)
    world.start()

    def refuse(last, path=None):
        raise OSError("card is read only")
    monkeypatch.setattr(files, "write_balance", refuse)
    machine = world.machine()
    machine.once()
    decisions = passes(world, machine, 2 * HOUR + 300)
    assert world.stored_push() is not None
    assert world.fields["push_active"] == 0.0, (
        "the push holds nothing once the balance is reached")
    assert decisions["cameras_far"].connected
    monkeypatch.undo()
    passes(world, machine, 60)
    assert world.stored_push() is None


def test_a_push_ends_after_five_days(tmp_path):
    world = World(tmp_path)
    world.start()
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    machine.once()
    world.advance(5 * DAY - 60, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 1.0
    assert not decisions["cameras_far"].connected
    world.advance(60, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 0.0
    assert "push_ends_at" not in world.fields
    assert world.stored_push() is None
    assert decisions["cameras_far"].connected


def test_a_push_that_ran_out_while_the_controller_was_down_ends_on_start(
        tmp_path):
    world = World(tmp_path)
    world.start()
    world.advance(6 * DAY, high=3.40)
    decisions = world.machine().once()
    assert world.fields["push_active"] == 0.0
    assert world.stored_push() is None
    assert decisions["cameras_far"].connected


def test_a_restart_in_the_middle_of_a_push_keeps_the_push_and_the_hold(
        tmp_path):
    world = World(tmp_path)
    world.start()
    first = world.machine()
    first.once()
    passes(world, first, HOUR)
    left = world.fields["hold_remaining_s"]
    second = world.machine()
    world.advance(60)
    decisions = second.once()
    assert world.fields["push_active"] == 1.0
    assert not decisions["cameras_far"].connected
    assert world.fields["hold_remaining_s"] == left - 60
    passes(world, second, HOUR - 60)
    assert world.stored_push() is None, "the hold restored from the state " \
                                        "did not complete on time"


def test_a_reboot_in_the_middle_of_a_push_keeps_the_push_and_the_record(
        tmp_path):
    world = World(tmp_path)
    files.write_balance(NOON.timestamp() - 30 * DAY, world.record)
    world.start()
    first = world.machine()
    first.once()
    passes(world, first, HOUR)
    world.boot = "another-boot"
    world.mono = 50.0
    world.readings = cells(taken=world.mono)
    decisions = world.machine().once()
    assert world.fields["push_active"] == 1.0
    assert not decisions["cameras_far"].connected
    assert world.fields["last_balance_time"] == NOON.timestamp() - 30 * DAY
    assert world.fields["hold_remaining_s"] == 2 * HOUR, (
        "a hold timed on another boot's clock cannot be carried over")


def test_when_a_push_ends_the_overrides_and_auto_off_apply_as_they_stand(
        tmp_path):
    """The restore rule. The push never writes the switches it is laid
    over, so when it ends each override still in force binds again, one
    that ended meanwhile has gone, and auto off is as its box says."""
    world = World(tmp_path)
    now = NOON.timestamp()
    override.force("cameras_far", "on", now + 4 * HOUR, path=world.switches)
    override.force("cameras_near", "on", now + HOUR, path=world.switches)
    override.set_auto_off("nvr", False, path=world.switches)
    world.start()
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    decisions = machine.once()
    assert not decisions["cameras_far"].connected
    assert not decisions["nvr"].connected
    passes(world, machine, 2 * HOUR, high=3.40)
    assert "cameras_near" not in files.read_switches(world.switches)["loads"]
    override.stop_push(path=world.switches)
    world.advance(60, high=3.40)
    decisions = machine.once()
    assert decisions["cameras_far"].connected
    assert decisions["cameras_far"].reason == "forced on by an operator"
    assert decisions["cameras_near"].reason != "forced on by an operator"
    assert decisions["nvr"].connected
    stored = files.read_switches(world.switches)
    assert stored["loads"]["cameras_far"]["expires_epoch"] == now + 4 * HOUR
    assert stored["auto_off"] == {}


def test_a_change_made_during_a_push_stands_when_it_ends(tmp_path):
    world = World(tmp_path)
    world.start()
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    machine.once()
    override.force("cameras_far", "off", NOON.timestamp() + 4 * HOUR,
                   path=world.switches)
    override.set_auto_off("nvr", True, path=world.switches)
    override.stop_push(path=world.switches)
    world.advance(60, high=3.40)
    decisions = machine.once()
    assert decisions["cameras_far"].reason == "forced off by an operator"
    # Off a minute, so it waits out its minimum off time like any load.
    assert decisions["cameras_near"].reason_code == decide.HELD_BY_TIMER
    assert files.read_switches(world.switches)["auto_off"] == {"nvr": True}


def test_on_an_untrusted_clock_a_push_holds_and_nothing_is_recorded(tmp_path):
    world = World(tmp_path)
    world.start()
    world.trusted = False
    machine = world.machine()
    machine.once()
    decisions = passes(world, machine, 3 * HOUR)
    world.advance(4 * DAY)
    decisions = machine.once()
    assert not decisions["cameras_far"].connected
    assert world.stored_push() is not None
    assert world.fields["push_active"] == 1.0
    assert "push_hours_left" not in world.fields
    assert "balance_due" not in world.fields or (
        world.fields["balance_due"] == 1.0)
    assert files.read_balance(world.record)["last_balance_time"] is None
    assert world.fields["hold_remaining_s"] == 0.0


def test_a_dry_run_records_no_balance_and_ends_no_push(tmp_path):
    world = World(tmp_path)
    world.start()
    world.advance(6 * DAY)
    world.machine().once(apply=False, persist=False)
    assert world.stored_push() is not None
    assert files.read_balance(world.record)["last_balance_time"] is None


def test_a_push_on_a_node_whose_block_has_no_push_is_taken_out(tmp_path):
    world = World(tmp_path, block={"sources": BLOCK["sources"]})
    world.start()
    decisions = world.machine().once()
    assert world.fields["push_active"] == 0.0
    assert world.stored_push() is None
    assert decisions["cameras_far"].connected


def test_a_push_on_a_node_with_no_push_is_kept_until_the_clock_is_trusted(
        tmp_path):
    world = World(tmp_path, block={"sources": BLOCK["sources"]},
                  trusted=False)
    world.start()
    machine = world.machine()
    machine.once()
    assert world.stored_push() is not None
    world.trusted = True
    world.advance(60)
    machine.once()
    assert world.stored_push() is None


def test_the_record_reaches_the_card_before_the_state_that_completes_it(
        tmp_path, monkeypatch):
    world = World(tmp_path)
    order = []
    record, state = files.write_balance, files.write_state

    def recorded(*args, **kwargs):
        order.append("record")
        return record(*args, **kwargs)

    def stated(*args, **kwargs):
        order.append("state")
        return state(*args, **kwargs)
    monkeypatch.setattr(files, "write_balance", recorded)
    monkeypatch.setattr(files, "write_state", stated)
    machine = world.machine()
    machine.once()
    passes(world, machine, 2 * HOUR - 60)
    order.clear()
    passes(world, machine, 60)
    assert world.fields["balance_hold_done"] == 1.0
    assert order == ["record", "state"]


def test_a_balance_the_card_refused_is_recorded_after_a_restart(
        tmp_path, monkeypatch):
    """The hold completed, the card refused the record, and the service
    restarted. The restarted loop does not take the hold as completed, so
    the next hold records the balance."""
    world = World(tmp_path)

    def refuse(last, path=None):
        raise OSError("card is read only")
    monkeypatch.setattr(files, "write_balance", refuse)
    first = world.machine()
    first.once()
    passes(world, first, 2 * HOUR + 120)
    assert world.fields["balance_hold_done"] == 1.0
    monkeypatch.undo()
    second = world.machine()
    passes(world, second, 60)
    assert world.fields["balance_hold_done"] == 0.0
    assert world.fields["hold_remaining_s"] == 2 * HOUR
    passes(world, second, 2 * HOUR)
    assert files.read_balance(world.record)["last_balance_time"] == (
        world.now.timestamp())


def test_a_restart_between_the_record_and_the_state_keeps_the_balance(
        tmp_path):
    """The process stops after the record reaches the card and before the
    state and the switches are written. The restarted loop finds the
    balance on the card and ends the push."""
    world = World(tmp_path)
    pushed = world.start()
    first = world.machine()
    first.once()
    passes(world, first, 2 * HOUR - 60)
    state = world.tmp / "state.json"
    before = state.read_text()
    passes(world, first, 60)
    reached = NOON.timestamp() + 2 * HOUR
    assert files.read_balance(world.record)["last_balance_time"] == reached
    state.write_text(before)
    files.write_switches(dict(files.read_switches(world.switches),
                              balance_push=pushed), world.switches)
    world.advance(60)
    decisions = world.machine().once()
    assert world.stored_push() is None
    assert world.fields["push_active"] == 0.0
    assert world.fields["last_balance_time"] >= reached
    assert decisions["cameras_far"].connected


def test_a_push_started_while_a_completed_hold_stands_ends_on_the_next_pass(
        tmp_path):
    world = World(tmp_path)
    machine = world.machine()
    machine.once()
    passes(world, machine, 3 * HOUR)
    assert files.read_balance(world.record)["last_balance_time"] == (
        NOON.timestamp() + 2 * HOUR)
    world.start()
    decisions = passes(world, machine, 60)
    assert world.stored_push() is None
    assert world.fields["push_active"] == 0.0
    assert files.read_balance(world.record)["last_balance_time"] == (
        world.now.timestamp())
    assert decisions["cameras_far"].connected


def test_a_push_ends_at_top_balance_when_the_clock_stepped_back_after_it(
        tmp_path, monkeypatch):
    """A trusted clock that steps back puts the hold's wall time before the
    push's start. The hold still ends the push, and is recorded once."""
    world = World(tmp_path)
    world.start()
    writes = []
    real = files.write_balance

    def counted(last, path=None):
        writes.append(last)
        real(last, path)
    monkeypatch.setattr(files, "write_balance", counted)
    machine = world.machine()
    machine.once()
    world.now -= datetime.timedelta(hours=6)
    passes(world, machine, 2 * HOUR - 60)
    assert world.stored_push() is not None
    decisions = passes(world, machine, 60)
    reached = world.now.timestamp()
    assert reached < NOON.timestamp()
    assert world.stored_push() is None
    assert world.fields["push_active"] == 0.0
    assert decisions["cameras_far"].connected
    passes(world, machine, HOUR)
    assert writes == [reached]


def test_a_push_left_in_the_file_has_its_balance_recorded_once(
        tmp_path, monkeypatch):
    """A standing hold records its balance once for a push, however many
    passes the push cannot be taken out of the file."""
    world = World(tmp_path)
    world.start()
    world.end_push = lambda seen: False
    writes = []
    real = files.write_balance

    def counted(last, path=None):
        writes.append(last)
        real(last, path)
    monkeypatch.setattr(files, "write_balance", counted)
    machine = world.machine()
    machine.once()
    world.now -= datetime.timedelta(hours=6)
    passes(world, machine, 3 * HOUR)
    assert len(writes) == 1
    assert world.stored_push() is not None
    assert world.fields["push_active"] == 0.0


def test_a_push_that_cannot_be_taken_out_is_reported_once_and_tried_again(
        tmp_path, capsys):
    world = World(tmp_path)
    world.start()
    world.end_push = lambda seen: False
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    machine.once()
    world.advance(5 * DAY, high=3.40)
    machine.once()
    passes(world, machine, 300, high=3.40)
    assert capsys.readouterr().err.count("could not end the push") == 1
    assert world.stored_push() is not None
    assert world.fields["push_active"] == 0.0
    world.end_push = None
    passes(world, machine, 60, high=3.40)
    assert world.stored_push() is None


def test_a_tracker_that_fails_forgets_its_hold_and_says_so_once(
        tmp_path, monkeypatch, capsys):
    world = World(tmp_path)
    machine = world.machine()
    machine.once()
    passes(world, machine, HOUR)

    def broken(self, readings):
        raise ValueError("unreadable cells")
    real = balance.Tracker._reading
    monkeypatch.setattr(balance.Tracker, "_reading", broken)
    passes(world, machine, 180)
    assert capsys.readouterr().err.count("unreadable cells") == 1
    assert "hold_remaining_s" not in world.fields
    monkeypatch.setattr(balance.Tracker, "_reading", real)
    passes(world, machine, 60)
    assert world.fields["hold_remaining_s"] == 2 * HOUR


def test_a_clock_untrusted_for_as_long_as_the_push_ends_it(tmp_path):
    world = World(tmp_path)
    world.start()
    world.trusted = False
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    machine.once()
    world.advance(5 * DAY - 60, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 1.0
    assert not decisions["cameras_far"].connected
    world.advance(60, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 0.0
    assert decisions["cameras_far"].connected
    assert world.stored_push() is None
    assert files.read_balance(world.record)["last_balance_time"] is None


def test_the_untrusted_time_that_ends_a_push_has_no_break(tmp_path):
    world = World(tmp_path)
    world.start()
    world.trusted = False
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    machine.once()
    world.advance(3 * DAY, high=3.40)
    machine.once()
    world.trusted = True
    world.advance(60, high=3.40)
    machine.once()
    assert world.fields["push_active"] == 1.0
    world.trusted = False
    world.advance(3 * DAY, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 1.0
    assert not decisions["cameras_far"].connected


def test_a_push_ahead_of_a_stepped_back_clock_ends_its_longest_after(
        tmp_path):
    """The clock steps back two days past the push's start. The push ends
    five days after the first pass that found it so, not five days after its
    stored start, which would hold the cameras back for seven."""
    world = World(tmp_path)
    world.start()
    machine = world.machine()
    world.readings = cells(high=3.40, taken=world.mono)
    machine.once()
    world.now -= datetime.timedelta(days=2)
    world.advance(60, high=3.40)
    machine.once()
    found = world.now.timestamp()
    assert world.fields["push_ends_at"] == found + 5 * DAY
    world.advance(5 * DAY - 60, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 1.0
    assert not decisions["cameras_far"].connected
    world.advance(60, high=3.40)
    decisions = machine.once()
    assert world.fields["push_active"] == 0.0
    assert world.stored_push() is None
    assert decisions["cameras_far"].connected


def test_the_guide_gives_the_longest_push_the_node_file_sets():
    guide = (REPO / "docs" / "operating.md").read_text()
    days = load_block()["push"]["longest"] / DAY
    assert days == balance.PUSH_SECONDS / DAY
    node = config.load(DOWNSTAIRS, known_drivers=drivers.names())
    longest = spec.load_balance(node, spec.load_control(node))["push"][
        "longest"]
    assert longest == days * DAY
    assert "- %d days pass." % days in guide
    assert "When that reaches %d days, the push" % days in guide


def test_the_documented_block_is_the_downstairs_block():
    """The guide shows the block an operator copies. It must read as the
    one the blind runs."""
    guide = (REPO / "docs" / "operating.md").read_text()
    start = guide.index("```yaml\nbalance:")
    shown = yaml.safe_load(guide[start + len("```yaml\n"):
                                 guide.index("```", start + 8)])
    with open(DOWNSTAIRS) as handle:
        node = yaml.safe_load(handle)
    assert shown["balance"] == node["control"]["balance"]

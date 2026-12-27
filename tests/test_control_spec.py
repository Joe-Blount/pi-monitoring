"""Reading a control block, and every way it is refused.

A node file is edited by hand about a machine an hour away. Each refusal here
exists because the alternative is a relay doing the opposite of what somebody
meant, found weeks later from a gap in the data.
"""

import datetime

import pytest

from monitoring.control import spec


class FakeDevice:
    def __init__(self, name, enabled=True):
        self.name = name
        self.enabled = enabled


class FakeNode:
    def __init__(self, loads, devices=("bms", "mppt"), disabled=(),
                 trigger="high"):
        self.devices = [FakeDevice(name) for name in devices]
        self.devices += [FakeDevice(name, enabled=False) for name in disabled]
        self.control = {"loads": loads}
        self.battery = {}
        if trigger is not None:
            self.control["relay_trigger"] = trigger


LADDER = {
    "source": {"device": "bms", "field": "state_of_charge_pct"},
    "stale_after": "10m",
    "release_margin_pct": 15,
    "enter_after_readings": 2,
    "restore_dwell": "15m",
    "floor": {"sources": [
        {"device": "bms", "field": "cell_min_volts",
         "shed_below": 3.15, "restore_above": 3.25},
    ]},
    "tiers": [
        {"below_pct": 50, "schedule": {"type": "clock",
                                       "on_from": "05:00", "on_to": "22:00"}},
        {"below_pct": 25, "schedule": {
            "type": "solar",
            "on_windows": [
                {"from": ["sunrise", "-1h"], "to": ["sunrise", "2h"]},
                {"from": ["sunset", "-2h"], "to": ["sunset", "1h"]},
            ]}},
        {"below_pct": 10, "schedule": {"type": "never"}},
    ],
}

CAMERAS = {
    "type": "dc_branch",
    "enabled": True,
    "control_pin": 23,
    "polarity": "energize_to_shed",
    "min_run": "10m",
    "min_off": "30m",
    "shed_ladder": LADDER,
}


def parse(load=None, **changes):
    merged = dict(load or CAMERAS)
    merged.update(changes)
    return spec.load_spec("cameras", merged, {"bms", "mppt"})


def with_ladder(**changes):
    ladder = dict(LADDER)
    ladder.update(changes)
    return parse(shed_ladder=ladder)


def refused(load=None, **changes):
    with pytest.raises(spec.SpecError) as raised:
        parse(load, **changes)
    return str(raised.value)


# -- the shipped shape ------------------------------------------------------

def test_the_shipped_camera_load_parses():
    out = parse()
    assert out["control_pin"] == 23
    assert out["polarity"] == "energize_to_shed"
    assert out["min_off"] == 1800.0
    ladder = out["shed_ladder"]
    assert [tier["below_pct"] for tier in ladder["tiers"]] == [50.0, 25.0, 10.0]
    assert ladder["stale_after"] == 600.0
    assert ladder["restore_dwell"] == 900.0
    assert ladder["floor"]["sources"][0]["shed_below"] == 3.15


def test_times_and_durations_are_converted_not_passed_through():
    """The decision compares minutes and seconds. A string arriving there
    would raise inside the loop rather than be refused at the edge."""
    ladder = parse()["shed_ladder"]
    assert ladder["tiers"][0]["schedule"]["on_from"] == 300
    assert ladder["tiers"][0]["schedule"]["on_to"] == 1320
    # A solar offset comes out as a timedelta, not a number of seconds,
    # because the decision adds it to a datetime. Every other duration here
    # stays a float, since those are compared against a monotonic clock.
    window = ladder["tiers"][1]["schedule"]["on_windows"][0]
    assert window["from"] == ("sunrise", datetime.timedelta(hours=-1))
    assert window["to"] == ("sunrise", datetime.timedelta(hours=2))


# -- a typo must not read as a comment --------------------------------------

@pytest.mark.parametrize("where,change", [
    ("load", {"min_offf": "30m"}),
    ("load", {"polarityy": "energize_to_shed"}),
])
def test_an_unknown_key_on_a_load_is_refused(where, change):
    """The whole reason this module refuses rather than defaults.

    A misspelled threshold leaves the default in place, the load behaves as
    though the line was never written, and the file reads as though it was.
    """
    message = refused(**change)
    assert "unknown key" in message
    assert "reads as though it did not" in message


def test_an_unknown_key_inside_the_ladder_is_refused():
    assert "unknown key" in refused(shed_ladder=dict(LADDER, margin=15))


def test_an_unknown_key_inside_a_tier_is_refused():
    broken = dict(LADDER)
    broken["tiers"] = [dict(LADDER["tiers"][0], below=50)]
    assert "unknown key" in refused(shed_ladder=broken)


def test_an_unknown_key_inside_a_schedule_is_refused():
    broken = dict(LADDER)
    broken["tiers"] = [{"below_pct": 50,
                        "schedule": {"type": "clock", "on_from": "05:00",
                                     "on_to": "22:00", "on_until": "23:00"}}]
    assert "unknown key" in refused(shed_ladder=broken)


def test_an_unknown_key_inside_a_floor_source_is_refused():
    broken = dict(LADDER)
    broken["floor"] = {"sources": [
        {"device": "bms", "field": "cell_min_volts",
         "shed_below": 3.15, "restore_above": 3.25, "hysteresis": 0.1}]}
    assert "unknown key" in refused(shed_ladder=broken)


def test_an_unknown_key_on_the_floor_itself_is_refused():
    """A bound written beside the sources rather than inside one would sit
    in the file looking like a floor nothing reads."""
    broken = dict(LADDER)
    broken["floor"] = {"sources": LADDER["floor"]["sources"],
                       "shed_below": 3.1}
    assert "unknown key" in refused(shed_ladder=broken)


def test_an_unknown_key_inside_the_source_is_refused():
    assert "unknown key" in refused(shed_ladder=dict(
        LADDER, source={"device": "bms", "field": "state_of_charge_pct",
                        "unit": "pct"}))


def test_an_unknown_key_inside_a_solar_window_is_refused():
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar",
        "on_windows": [{"from": ["sunrise", "-1h"], "to": ["sunrise", "1h"],
                        "until": "dark"}]}}])
    assert "unknown key" in refused(shed_ladder=broken)


@pytest.mark.parametrize("where,load", [
    ("load", None),
    ("load", "dc_branch"),
    ("shed_ladder", dict(CAMERAS, shed_ladder=None)),
    ("shed_ladder", dict(CAMERAS, shed_ladder="see above")),
    ("source", dict(CAMERAS, shed_ladder=dict(LADDER, source=None))),
    ("floor", dict(CAMERAS, shed_ladder=dict(LADDER, floor=None))),
    ("floor source",
     dict(CAMERAS, shed_ladder=dict(LADDER, floor={"sources": [None]}))),
    ("tier", dict(CAMERAS, shed_ladder=dict(LADDER, tiers=[None]))),
    ("schedule", dict(CAMERAS, shed_ladder=dict(
        LADDER, tiers=[{"below_pct": 50, "schedule": None}]))),
    ("window", dict(CAMERAS, shed_ladder=dict(
        LADDER, tiers=[{"below_pct": 50, "schedule": {
            "type": "solar", "on_windows": [None]}}]))),
])
def test_a_key_with_nothing_after_it_is_refused_as_not_a_mapping(where, load):
    """YAML reads a key with nothing after it as nothing at all. A mapping
    that arrives as None or as a word is refused with the place named,
    rather than crashing on the first key read out of it, because the
    person reading the message is standing at the machine."""
    with pytest.raises(spec.SpecError) as raised:
        spec.load_spec("cameras", load, {"bms", "mppt"})
    assert "expected a mapping" in str(raised.value), where


# -- the ladder must descend ------------------------------------------------

@pytest.mark.parametrize("values", [
    [50, 25, 30],
    [25, 50],
    [50, 50],
])
def test_tiers_must_descend_strictly(values):
    """Everything that reasons about depth depends on the latched set being a
    prefix of the ladder, and that holds only because the tiers descend
    strictly and share one margin."""
    broken = dict(LADDER)
    broken["tiers"] = [{"below_pct": value, "schedule": {"type": "never"}}
                       for value in values]
    assert "descend strictly" in refused(shed_ladder=broken)


def test_a_release_margin_that_coincides_with_the_next_entry_is_allowed():
    """With a margin of fifteen the ten tier releases above twenty-five and
    the twenty-five tier enters below it. That is the shipped ladder and the
    conservative answer at the boundary, so the validator must permit it."""
    assert with_ladder(release_margin_pct=15)["shed_ladder"][
        "release_margin_pct"] == 15.0


def test_a_margin_of_zero_is_refused():
    assert "chatters" in refused(shed_ladder=dict(LADDER,
                                                  release_margin_pct=0))


def test_the_smallest_positive_margin_is_accepted():
    """Only zero chatters. Half a point is a margin."""
    assert with_ladder(release_margin_pct=0.5)["shed_ladder"][
        "release_margin_pct"] == 0.5


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "two"])
def test_enter_after_readings_must_be_a_whole_number_of_at_least_one(value):
    assert "whole number" in refused(
        shed_ladder=dict(LADDER, enter_after_readings=value))


def test_the_readings_needed_to_latch_default_to_two():
    """Two is the smallest count that rejects one glitched sample."""
    ladder = dict(LADDER)
    del ladder["enter_after_readings"]
    assert parse(shed_ladder=ladder)["shed_ladder"]["enter_after_readings"] == 2


def test_a_ladder_with_no_tiers_is_refused():
    """An empty list is a ladder that never sheds, and the file reads as
    though it had one."""
    assert "at least one tier" in refused(shed_ladder=dict(LADDER, tiers=[]))


@pytest.mark.parametrize("missing", ["below_pct", "schedule"])
def test_a_tier_needs_a_threshold_and_a_schedule(missing):
    tier = {"below_pct": 50, "schedule": {"type": "never"}}
    del tier[missing]
    assert "needs %s" % missing in refused(
        shed_ladder=dict(LADDER, tiers=[tier]))


@pytest.mark.parametrize("value", ["fifty", True])
def test_a_threshold_must_be_a_number(value):
    """A word is not a number, and neither is a yes: true would read as one
    percent and the tier would latch at the bottom of the pack."""
    broken = dict(LADDER, tiers=[{"below_pct": value,
                                  "schedule": {"type": "never"}}])
    assert "must be a number" in refused(shed_ladder=broken)
    assert "must be a number" in refused(
        shed_ladder=dict(LADDER, release_margin_pct=value))


@pytest.mark.parametrize("value", [100, 0.5])
def test_below_pct_reaches_from_a_fraction_of_a_point_to_a_full_pack(value):
    """A hundred latches on any discharge at all and half a point is the
    bottom of the pack. Both are percentages above zero."""
    broken = dict(LADDER, tiers=[{"below_pct": value,
                                  "schedule": {"type": "never"}}])
    tiers = parse(shed_ladder=broken)["shed_ladder"]["tiers"]
    assert tiers[0]["below_pct"] == float(value)


# -- sources ----------------------------------------------------------------

def test_a_source_naming_an_undeclared_device_is_refused():
    """The failure this replaces was silent: nothing read the device, the
    ladder held its default forever, and a probe reported every device fine."""
    message = refused(shed_ladder=dict(
        LADDER, source={"device": "shunt", "field": "state_of_charge_pct"}))
    assert "does not declare" in message
    assert "bms" in message


def test_a_floor_source_naming_an_undeclared_device_is_refused():
    broken = dict(LADDER)
    broken["floor"] = {"sources": [{"device": "nope", "field": "v",
                                    "shed_below": 1, "restore_above": 2}]}
    assert "does not declare" in refused(shed_ladder=broken)


@pytest.mark.parametrize("missing", ["device", "field"])
def test_a_source_needs_a_device_and_a_field(missing):
    source = {"device": "bms", "field": "state_of_charge_pct"}
    del source[missing]
    assert "needs a %s" % missing in refused(
        shed_ladder=dict(LADDER, source=source))


@pytest.mark.parametrize("value", [5, True, ""])
def test_a_field_name_must_be_text(value):
    """A reading is a mapping of names to numbers. A number or a yes used as
    a name matches nothing, so the ladder would wait forever on a field the
    device never writes."""
    assert "needs a field" in refused(
        shed_ladder=dict(LADDER, source={"device": "bms", "field": value}))


# -- the floor --------------------------------------------------------------

@pytest.mark.parametrize("missing", ["shed_below", "restore_above"])
def test_a_floor_source_needs_both_bounds(missing):
    """One bound is a threshold that chatters, not a floor."""
    source = {"device": "bms", "field": "cell_min_volts",
              "shed_below": 3.15, "restore_above": 3.25}
    del source[missing]
    broken = dict(LADDER, floor={"sources": [source]})
    assert missing in refused(shed_ladder=broken)


@pytest.mark.parametrize("shed,restore", [(3.25, 3.15), (3.15, 3.15)])
def test_a_floor_that_can_never_release_is_refused(shed, restore):
    broken = dict(LADDER, floor={"sources": [
        {"device": "bms", "field": "cell_min_volts",
         "shed_below": shed, "restore_above": restore}]})
    assert "can never release" in refused(shed_ladder=broken)


def test_a_floor_with_no_sources_is_refused():
    assert "at least one source" in refused(
        shed_ladder=dict(LADDER, floor={"sources": []}))


def test_a_ladder_may_have_no_floor_at_all():
    ladder = dict(LADDER)
    del ladder["floor"]
    assert parse(shed_ladder=ladder)["shed_ladder"]["floor"] is None


# -- schedules --------------------------------------------------------------

def test_an_unknown_schedule_type_is_refused():
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "whenever"}}])
    assert "type must be one of" in refused(shed_ladder=broken)


def test_a_clock_schedule_needs_both_ends():
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": "05:00"}}])
    assert "needs on_to" in refused(shed_ladder=broken)


def test_a_clock_schedule_whose_ends_coincide_is_refused():
    """Either a whole day or none of it, and the file does not say which."""
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": "05:00",
                                               "on_to": "05:00"}}])
    assert "whole day or none of it" in refused(shed_ladder=broken)


def test_a_clock_window_may_wrap_midnight():
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": "22:00",
                                               "on_to": "05:00"}}])
    schedule = parse(shed_ladder=broken)["shed_ladder"]["tiers"][0]["schedule"]
    assert schedule["on_from"] == 1320 and schedule["on_to"] == 300


@pytest.mark.parametrize("value,minutes", [
    ("00:30", 30),
    ("05:30", 330),
    ("23:59", 1439),
    ("24:00", 1440),
])
def test_a_time_of_day_is_minutes_after_midnight(value, minutes):
    """Both ends of the day are times. Midnight is 00:00 at the start and
    24:00 at the end, so a window can close at midnight without being
    written the way round that wraps."""
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": "12:00",
                                               "on_to": value}}])
    schedule = parse(shed_ladder=broken)["shed_ladder"]["tiers"][0]["schedule"]
    assert schedule["on_to"] == minutes


@pytest.mark.parametrize("value", ["24:01", "24:30", "24:59"])
def test_a_time_past_the_end_of_the_day_is_refused(value):
    """The hour of 24 exists only for the minute that closes the day."""
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": "12:00",
                                               "on_to": value}}])
    assert "not a time of day" in refused(shed_ladder=broken)


@pytest.mark.parametrize("value", ["5pm", "25:00", "noon", 500, "05:0a"])
def test_a_time_that_is_not_a_time_is_refused(value):
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": value,
                                               "on_to": "22:00"}}])
    assert refused(shed_ladder=broken)


def test_a_solar_window_naming_an_event_that_does_not_exist_is_refused():
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar",
        "on_windows": [{"from": ["dawn", "-1h"], "to": ["sunrise", "1h"]}]}}])
    assert "it must be one of" in refused(shed_ladder=broken)


def test_a_solar_window_needs_both_edges():
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar",
        "on_windows": [{"from": ["sunrise", "-1h"]}]}}])
    assert "needs a to" in refused(shed_ladder=broken)


@pytest.mark.parametrize("edge", [["sunrise", "-1h", "sharp"], "sunrise"])
def test_a_window_edge_is_exactly_an_event_and_an_offset(edge):
    """A bare event, or an event with two offsets, is refused with the
    shape it should have rather than read as far as it goes."""
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar",
        "on_windows": [{"from": edge, "to": ["sunrise", "1h"]}]}}])
    assert "an event and an offset" in refused(shed_ladder=broken)


def test_a_solar_schedule_with_no_windows_is_refused():
    """An empty list reads as scheduled while behaving as never."""
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar", "on_windows": []}}])
    assert "at least one window" in refused(shed_ladder=broken)


@pytest.mark.parametrize("key", ["on_from", "on_to"])
def test_a_solar_schedule_carrying_a_clock_end_is_refused(key):
    """The other way round from a clock schedule carrying windows, and
    refused for the same reason: the end would sit in the file looking
    like it bounded the windows."""
    schedule = {"type": "solar", key: "05:00",
                "on_windows": [{"from": ["sunrise", "-1h"],
                                "to": ["sunrise", "1h"]}]}
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": schedule}])
    assert "no on_from or on_to" in refused(shed_ladder=broken)


def test_a_never_schedule_takes_nothing_else():
    """Keys beside it would read as though they were in force."""
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "never",
                                               "on_from": "05:00"}}])
    assert refused(shed_ladder=broken)


def test_a_clock_schedule_carrying_solar_windows_is_refused():
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "clock", "on_from": "05:00", "on_to": "22:00",
        "on_windows": [{"from": ["sunrise", "-1h"],
                        "to": ["sunrise", "1h"]}]}}])
    assert "no on_windows" in refused(shed_ladder=broken)


# -- polarity and the pin ---------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "normally_closed", "shed"])
def test_polarity_must_be_one_of_the_two_names(value):
    """It decides what a dead controller leaves behind, and the two loads
    here want opposite answers, so there is no safe default."""
    assert "no safe default" in refused(polarity=value)


@pytest.mark.parametrize("value", [None, "23", 23.0, True])
def test_a_control_pin_must_be_a_whole_number(value):
    assert "control_pin" in refused(control_pin=value)


def test_a_load_with_no_ladder_is_refused():
    broken = dict(CAMERAS)
    del broken["shed_ladder"]
    with pytest.raises(spec.SpecError) as raised:
        spec.load_spec("cameras", broken, {"bms"})
    assert "needs a shed_ladder" in str(raised.value)


def test_a_load_name_that_is_not_text_is_refused():
    node = FakeNode({"cameras": dict(CAMERAS),
                     123: {"type": "dc_branch", "enabled": False}})
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    assert "a load name must be text" in str(raised.value)


# -- types ------------------------------------------------------------------

def test_a_load_type_nothing_drives_is_refused():
    assert "not a type this controller drives" in refused(type="hot_tub")


# -- a CPU fan --------------------------------------------------------------

FAN = {
    "type": "cpu_fan",
    "enabled": True,
    "control_pin": 24,
    "polarity": "energize_to_connect",
    "source": {"device": "host", "field": "cpu_temp_f"},
    "stale_after": "2m",
    "run_above_f": 165,
    "stop_below_f": 145,
    "min_run": "2m",
    "min_off": "2m",
}


def parse_fan(**changes):
    merged = dict(FAN)
    merged.update(changes)
    return spec.load_spec("cpu_fan", merged, {"host"})


def fan_refused(**changes):
    with pytest.raises(spec.SpecError) as raised:
        parse_fan(**changes)
    return str(raised.value)


def test_a_cpu_fan_parses_to_what_its_decision_reads():
    assert parse_fan() == {
        "name": "cpu_fan", "type": "cpu_fan", "control_pin": 24,
        "polarity": "energize_to_connect", "min_run": 120.0,
        "min_off": 120.0,
        "source": {"device": "host", "field": "cpu_temp_f"},
        "stale_after": 120.0, "run_above_f": 165.0, "stop_below_f": 145.0}


@pytest.mark.parametrize("key", ["source", "stale_after", "run_above_f",
                                 "stop_below_f"])
def test_a_cpu_fan_missing_a_required_key_is_refused(key):
    merged = dict(FAN)
    del merged[key]
    with pytest.raises(spec.SpecError) as raised:
        spec.load_spec("cpu_fan", merged, {"host"})
    assert "needs %s" % key in str(raised.value)


@pytest.mark.parametrize("run,stop", [(150, 150), (140, 150)])
def test_a_cpu_fan_whose_bounds_do_not_leave_a_gap_is_refused(run, stop):
    assert "must be above stop_below_f" in fan_refused(
        run_above_f=run, stop_below_f=stop)


def test_a_cpu_fan_with_an_unknown_key_is_refused():
    assert "unknown key(s) shed_ladder" in fan_refused(shed_ladder={})


def test_a_cpu_fan_reading_a_device_nothing_writes_is_refused():
    with pytest.raises(spec.SpecError) as raised:
        spec.load_spec("cpu_fan", FAN, {"bms"})
    assert "names device 'host'" in str(raised.value)


def test_a_cpu_fan_with_no_staleness_limit_is_refused():
    assert "must be positive" in fan_refused(stale_after="0s")


@pytest.mark.parametrize("key", ["run_above_f", "stop_below_f"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"),
                                   float("-inf")])
def test_a_cpu_fan_bound_that_is_not_finite_is_refused(key, value):
    """Every comparison against a NaN is false, so a fan with one as its
    upper bound never runs and a file saying it does reads as fine."""
    assert "finite" in fan_refused(**{key: value})


def test_a_floor_bound_that_is_not_finite_is_refused():
    floor = {"sources": [{"device": "bms", "field": "cell_min_volts",
                          "shed_below": float("nan"), "restore_above": 3.25}]}
    with pytest.raises(spec.SpecError) as raised:
        with_ladder(floor=floor)
    assert "finite" in str(raised.value)


def test_a_cpu_fan_threshold_that_is_not_a_number_is_refused():
    assert "run_above_f must be a number" in fan_refused(run_above_f="hot")


@pytest.mark.parametrize("key", ["control_pin", "polarity"])
def test_a_cpu_fan_without_its_relay_is_refused(key):
    merged = dict(FAN)
    del merged[key]
    with pytest.raises(spec.SpecError) as raised:
        spec.load_spec("cpu_fan", merged, {"host"})
    assert key in str(raised.value)


def test_a_disabled_load_is_not_returned():
    assert parse(enabled=False) is None


def test_a_ladder_naming_a_disabled_device_is_refused():
    """A disabled device never writes the cache, so no tier would latch and
    the controller would run and do nothing, which is the silent failure
    this module is written against."""
    node = FakeNode({"cameras": dict(CAMERAS, shed_ladder=dict(
        LADDER, source={"device": "shunt",
                        "field": "state_of_charge_pct"}))},
        disabled=("shunt",))
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    assert "declared and disabled" in str(raised.value)


@pytest.mark.parametrize("value", ["false", "no", 0, 1, None])
def test_enabled_must_be_a_yes_or_a_no(value):
    """The rule the device loader already applies. A loose test is the wrong
    way round for a setting whose purpose is to stop something: the string
    "false" is truthy and would read as yes."""
    assert "true or false" in refused(enabled=value)


@pytest.mark.parametrize("key", ["readback", "on_stale_data"])
def test_a_key_nothing_reads_yet_is_refused(key):
    """Both are specified in the node files and nothing acts on either. A
    key accepted and unread sits in the file looking like it is in force,
    which is the exact failure this module exists to prevent."""
    assert "unknown key" in refused(**{key: "whatever"})


def test_an_unknown_key_on_the_control_block_itself_is_refused():
    """These belong to the loop rather than to a load, and a misspelled
    loop_interval would silently leave the default in place."""
    node = FakeNode({"cameras": CAMERAS})
    node.control["loop_intervall"] = "30s"
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    assert "unknown key" in str(raised.value)


def test_a_path_for_the_loop_state_is_refused_by_name():
    """The loop's state belongs in tmpfs and nowhere else.

    It is rewritten every pass, so a path on the card is thousands of fsynced
    writes a day on the one part of the machine with no spare, and it buys
    nothing: the state carries the boot identity and a reader discards state
    from a previous boot, because the timers inside it are measured on a
    clock that restarts at zero.

    Refused by name rather than by the general unknown-key message, because
    somebody reading that message would go hunting for a typo in a key they
    spelled correctly.
    """
    node = FakeNode({"cameras": CAMERAS})
    node.control["state_file"] = "/var/lib/monitoring/somewhere.json"
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    message = str(raised.value)
    assert "state_file" in message
    assert "is not read here" in message
    assert "tmpfs" in message
    assert "unknown key" not in message, (
        "the general message sends the reader looking for a typo")


def test_a_clock_policy_is_refused_by_name():
    """What happens on an untrusted clock is fixed, not configured.

    Tiers whose schedule needs the time are suspended, tiers that never run
    still apply, the floor still applies, and a force-on is ignored. A clock
    block in the file would read as a choice somebody made, and nothing would
    honour it.
    """
    node = FakeNode({"cameras": CAMERAS})
    node.control["clock"] = {"require_sync_for_schedule": False,
                             "mode_when_unsynced": "shed"}
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    message = str(raised.value)
    assert "clock" in message
    assert "is not read here" in message
    assert "suspended" in message
    assert "unknown key" not in message, (
        "the general message sends the reader looking for a typo")


def test_tags_for_the_published_decisions_are_refused_by_name():
    """The decisions reach the database through a device declared like any
    other, so the tags they carry belong on that device. Refused by name,
    like the state path, so the reader is sent to the device block rather
    than hunting for a typo in a key they spelled correctly."""
    node = FakeNode({"cameras": CAMERAS})
    node.control["publish_as"] = {"site": "blind"}
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    message = str(raised.value)
    assert "publish_as" in message
    assert "is not read here" in message
    assert "driver: control" in message
    assert "unknown key" not in message


def test_a_restore_dwell_is_required_rather_than_defaulted():
    """Entry needs consecutive readings so one glitched sample cannot latch
    a tier. Release with no dwell lets one glitched sample clear every tier
    at once, and the minimum run time then extends the mistake."""
    ladder = dict(LADDER)
    del ladder["restore_dwell"]
    assert "needs restore_dwell" in refused(shed_ladder=ladder)


@pytest.mark.parametrize("dwell", [0, "5m", "599s"])
def test_a_restore_dwell_shorter_than_stale_after_is_refused(dwell):
    """The dwell is timed between readings, so a dwell shorter than the time
    a reading stays fresh lets one high sample release a tier."""
    ladder = dict(LADDER, restore_dwell=dwell)
    assert "restore_dwell" in refused(shed_ladder=ladder)
    assert "stale_after" in refused(shed_ladder=ladder)


def test_a_restore_dwell_equal_to_stale_after_is_accepted():
    assert with_ladder(restore_dwell="10m")["shed_ladder"][
        "restore_dwell"] == 600.0


@pytest.mark.parametrize("value", ["0s", "-5m"])
def test_a_staleness_limit_must_be_positive(value):
    """Zero or negative makes every reading stale forever, so nothing ever
    latches and nothing is ever published as a reason."""
    assert refused(shed_ladder=dict(LADDER, stale_after=value))


def test_the_smallest_positive_staleness_limit_is_accepted():
    assert with_ladder(stale_after="1s")["shed_ladder"]["stale_after"] == 1.0


def test_a_negative_minimum_time_is_refused():
    assert "cannot be negative" in refused(min_off="-30m")
    assert "cannot be negative" in refused(min_run="-1s")


def test_a_load_without_minimum_times_has_none():
    """Zero is the honest default: nothing holds the relay, and the file
    reads that way."""
    load = dict(CAMERAS)
    del load["min_run"]
    del load["min_off"]
    out = spec.load_spec("cameras", load, {"bms", "mppt"})
    assert out["min_run"] == 0.0
    assert out["min_off"] == 0.0


def test_a_duration_that_is_not_a_duration_is_refused_where_it_sits():
    """The message names the load and the key, because the person reading
    it has the file open."""
    message = refused(min_run="soon")
    assert "load cameras" in message
    assert "min_run" in message


@pytest.mark.parametrize("value", ["12:75", "23:60", "25:00", "-1:00",
                                   "12:-1"])
def test_each_part_of_a_time_is_range_checked(value):
    """Checking only the total accepts 12:75 as 13:15, which is a typo read
    as a time."""
    broken = dict(LADDER, tiers=[{"below_pct": 50,
                                  "schedule": {"type": "clock",
                                               "on_from": value,
                                               "on_to": "22:00"}}])
    assert refused(shed_ladder=broken)


def test_a_solar_window_that_ends_before_it_starts_is_refused():
    """Measured from the same event, so the comparison is exact. Such a
    window is never on, and the tier reads as scheduled while behaving as
    never."""
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar",
        "on_windows": [{"from": ["sunrise", "2h"],
                        "to": ["sunrise", "-1h"]}]}}])
    assert "never be on" in refused(shed_ladder=broken)


def test_a_solar_window_that_ends_where_it_starts_is_refused():
    """Zero width is never on, the same as ending first."""
    broken = dict(LADDER, tiers=[{"below_pct": 50, "schedule": {
        "type": "solar",
        "on_windows": [{"from": ["sunset", "-1h"],
                        "to": ["sunset", "-1h"]}]}}])
    assert "never be on" in refused(shed_ladder=broken)


@pytest.mark.parametrize("value", [0, -5, 101, 500])
def test_below_pct_must_be_a_percentage(value):
    broken = dict(LADDER, tiers=[{"below_pct": value,
                                  "schedule": {"type": "never"}}])
    assert "must be a percentage" in refused(shed_ladder=broken)


def test_a_floor_present_but_empty_is_refused():
    """The likeliest cause is a half-deleted floor, and silently dropping
    the only rule with nothing above it is the wrong way to resolve that."""
    assert refused(shed_ladder=dict(LADDER, floor={}))


# -- the whole block --------------------------------------------------------

def test_a_node_yields_only_the_loads_to_drive():
    node = FakeNode({"cameras": CAMERAS,
                     "irrigation": {"type": "sequenced_ac", "enabled": False},
                     "spare": dict(CAMERAS, enabled=False)})
    out = spec.load_control(node)
    assert sorted(out) == ["cameras"]


def test_one_unreadable_load_refuses_the_whole_block():
    """A controller running three loads out of four, on a machine nobody can
    reach, is worse than one that refuses to start and says why."""
    node = FakeNode({"cameras": CAMERAS,
                     "broken": dict(CAMERAS, polarity="sideways")})
    with pytest.raises(spec.SpecError):
        spec.load_control(node)


# -- the relay board's trigger -----------------------------------------------

@pytest.mark.parametrize("trigger", ["high", "low"])
def test_the_relay_trigger_reaches_every_load(trigger):
    node = FakeNode({"cameras": CAMERAS,
                     "recorder": dict(CAMERAS, control_pin=24)},
                    trigger=trigger)
    out = spec.load_control(node)
    assert {load["trigger"] for load in out.values()} == {trigger}


@pytest.mark.parametrize("trigger", [None, "", "active_low", "LOW", 1])
def test_a_block_that_drives_a_load_must_say_how_its_board_triggers(trigger):
    """A board that energizes on a low input, driven as one that energizes
    on a high one, does the opposite of every decision. There is no safe
    guess, so the block is refused until it says."""
    node = FakeNode({"cameras": CAMERAS}, trigger=trigger)
    with pytest.raises(spec.SpecError) as raised:
        spec.load_control(node)
    assert "relay_trigger" in str(raised.value)


def test_a_block_with_nothing_to_drive_needs_no_trigger():
    node = FakeNode({"spare": dict(CAMERAS, enabled=False)}, trigger=None)
    assert spec.load_control(node) == {}


# -- the vent fan ------------------------------------------------------------

VENT = {
    "type": "vent_fan",
    "control_pin": 26,
    "polarity": "energize_to_connect",
    "on_stale_data": "deny",
    "inside": {"device": "box", "field": "temp"},
    "outside": {"device": "outdoor_temp", "field": "temp"},
    "stale_after": "10m",
    "run_if_all": {"inside_above_f": 80.0, "outside_cooler_by_f": 10.0},
    "stop_if_any": {"inside_below_f": 77.0,
                    "outside_cooler_by_less_than_f": 6.0,
                    "outside_below_f": None},
    "run_dwell": "2m",
    "stop_dwell": "5m",
    "min_run": "5m",
    "min_off": "5m",
    "readback": {"source": "none", "pin": None},
}
VENT_DEVICES = {"box", "outdoor_temp"}


def vent(**changes):
    merged = dict(VENT, **changes)
    return spec.load_spec("vent_fan", merged, VENT_DEVICES)


def vent_refused(**changes):
    with pytest.raises(spec.SpecError) as e:
        vent(**changes)
    return str(e.value)


def test_a_vent_fan_parses_to_what_its_decision_reads():
    parsed = vent()
    assert parsed["inside_above_f"] == 80.0
    assert parsed["outside_cooler_by_less_than_f"] == 6.0
    assert parsed["outside_below_f"] is None
    assert parsed["run_dwell"] == 120.0
    assert parsed["stop_dwell"] == 300.0
    assert parsed["min_run"] == 300.0


def test_a_disabled_vent_fan_is_not_driven():
    assert vent(enabled=False) is None


@pytest.mark.parametrize("key", ["inside", "outside", "stale_after",
                                 "run_if_all", "stop_if_any", "run_dwell",
                                 "stop_dwell"])
def test_a_vent_fan_missing_a_required_key_is_refused(key):
    merged = {k: v for k, v in VENT.items() if k != key}
    with pytest.raises(spec.SpecError, match=key):
        spec.load_spec("vent_fan", merged, VENT_DEVICES)


def test_a_vent_fan_with_an_unknown_key_is_refused():
    with pytest.raises(spec.SpecError):
        vent(colour="red")


def test_a_vent_fan_on_a_device_nothing_writes_is_refused():
    with pytest.raises(spec.SpecError):
        spec.load_spec("vent_fan", VENT, {"box"})


def test_a_vent_fan_reading_one_sensor_twice_is_refused():
    assert "different sensors" in vent_refused(outside=VENT["inside"])


def test_a_vent_fan_that_would_run_on_stale_data_is_refused():
    assert "must be deny" in vent_refused(on_stale_data="fallback")


def test_a_vent_fan_inside_bounds_must_leave_a_gap():
    assert "inside_above_f" in vent_refused(
        run_if_all={"inside_above_f": 77.0, "outside_cooler_by_f": 10.0})


def test_a_vent_fan_cooler_bounds_must_leave_a_gap():
    assert "outside_cooler_by_f" in vent_refused(
        run_if_all={"inside_above_f": 80.0, "outside_cooler_by_f": 6.0})


def test_a_vent_fan_with_a_readback_nothing_acts_on_is_refused():
    assert "readback" in vent_refused(readback={"source": "load"})


# -- battery heating --------------------------------------------------------

HEATER = {
    "type": "battery_heating",
    "control_pin": 24,
    "polarity": "energize_to_connect",
    "on_stale_data": "fallback",
    "temperature": {
        "sources": [{"device": "pack1", "field": "temp_1"},
                    {"device": "pack2", "field": "temp_1"}],
        "fallback_sources": [],
        "max_disagreement_f": 15,
        "stale_after": "10m",
    },
    "heat_if_all": {"coldest_below_f": 41.0},
    "stop_if_any": {"coldest_above_f": 50.0, "any_sensor_above_f": 104.0},
    "heat_dwell": "5m",
    "stop_dwell": "5m",
    "min_off": "15m",
    "require_production": {
        "enabled": True,
        "source": {"device": "inverter", "field": "pv_volts"},
        "above_volts": 80,
        "stale_after": "10m",
    },
    "limits": {"max_run_per_day": "6h", "cooldown": "15m"},
    "preheat": {
        "enabled": True,
        "lead": "2h",
        "soc": {"sources": [
            {"device": "pack1", "field": "state_of_charge_pct"},
            {"device": "pack2", "field": "state_of_charge_pct"}],
            "stale_after": "10m"},
        "soc_above_pct": 40,
        "forecast": {"source": {"device": "forecast", "field": "shortwave_wm2"},
                     "above_wm2": 150,
                     "stale_after": "18h"},
    },
    "readback": {"source": "none", "pin": None},
}
HEATER_DEVICES = {"pack1", "pack2", "inverter", "forecast"}


def heater(**changes):
    return spec.load_spec("battery_heating", dict(HEATER, **changes),
                          HEATER_DEVICES)


def heater_refused(**changes):
    with pytest.raises(spec.SpecError) as raised:
        heater(**changes)
    return str(raised.value)


def with_part(part, **changes):
    """One nested block with some of its keys changed, for `heater_refused`."""
    return {part: dict(HEATER[part], **changes)}


def without(part, key):
    return {part: {k: v for k, v in HEATER[part].items() if k != key}}


def with_preheat(part=None, **changes):
    block = dict(HEATER["preheat"])
    if part is None:
        block.update(changes)
    else:
        block[part] = dict(block[part], **changes)
    return {"preheat": block}


def test_a_battery_heater_parses_to_what_its_decision_reads():
    parsed = heater()
    assert parsed["on_stale_data"] == "fallback"
    assert [s["device"] for s in parsed["sources"]] == ["pack1", "pack2"]
    assert parsed["stale_after"] == 600.0
    assert parsed["max_disagreement_f"] == 15.0
    assert parsed["coldest_below_f"] == 41.0
    assert parsed["coldest_above_f"] == 50.0
    assert parsed["any_sensor_above_f"] == 104.0
    assert parsed["heat_dwell"] == 300.0
    assert parsed["stop_dwell"] == 300.0
    assert parsed["min_off"] == 900.0
    assert parsed["production"] == {
        "source": {"device": "inverter", "field": "pv_volts"},
        "above_volts": 80.0, "stale_after": 600.0}
    assert parsed["max_run_per_day"] == 21600.0
    assert parsed["cooldown"] == 900.0


def test_the_preheat_block_parses_to_what_its_decision_reads():
    import datetime
    preheat = heater()["preheat"]
    assert preheat["lead"] == datetime.timedelta(hours=2)
    assert [s["device"] for s in preheat["soc_sources"]] == ["pack1", "pack2"]
    assert preheat["soc_stale_after"] == 600.0
    assert preheat["soc_above_pct"] == 40.0
    assert preheat["forecast_source"] == {"device": "forecast",
                                          "field": "shortwave_wm2"}
    assert preheat["forecast_above_wm2"] == 150.0
    assert preheat["forecast_stale_after"] == 64800.0


def test_the_charge_floor_block_parses_to_what_its_decision_reads():
    floor = heater(charge_floor={
        "sources": [{"device": "pack1", "field": "state_of_charge_pct"}],
        "below_pct": 50, "stale_after": "10m"})["charge_floor"]
    assert floor == {
        "sources": [{"device": "pack1", "field": "state_of_charge_pct"}],
        "below_pct": 50.0, "stale_after": 600.0}


def test_a_heater_with_no_charge_floor_has_none():
    assert heater()["charge_floor"] is None


@pytest.mark.parametrize("below", [0, 100, -5])
def test_a_charge_floor_outside_a_percentage_is_refused_by_its_own_block(below):
    block = {"sources": [{"device": "pack1", "field": "state_of_charge_pct"}],
             "below_pct": below, "stale_after": "10m"}
    assert "below_pct" in heater_refused(charge_floor=block)


def test_a_charge_floor_missing_a_key_is_refused():
    block = {"sources": [{"device": "pack1", "field": "state_of_charge_pct"}],
             "stale_after": "10m"}
    assert "below_pct" in heater_refused(charge_floor=block)


def test_a_heater_with_no_preheat_block_has_no_preheat():
    merged = {k: v for k, v in HEATER.items() if k != "preheat"}
    assert spec.load_spec("h", merged, HEATER_DEVICES)["preheat"] is None


def test_a_preheat_block_switched_off_needs_nothing_else_and_names_no_device():
    assert heater(preheat={"enabled": False})["preheat"] is None


def test_a_disabled_battery_heater_is_not_driven():
    assert heater(enabled=False) is None


def test_a_disabled_battery_heater_still_has_its_own_keys_checked():
    with pytest.raises(spec.SpecError):
        heater(enabled=False, colour="red")


@pytest.mark.parametrize("key", [
    "on_stale_data", "temperature", "heat_if_all", "stop_if_any", "heat_dwell",
    "stop_dwell", "require_production", "limits"])
def test_a_battery_heater_missing_a_required_key_is_refused(key):
    merged = {k: v for k, v in HEATER.items() if k != key}
    with pytest.raises(spec.SpecError, match=key):
        spec.load_spec("h", merged, HEATER_DEVICES)


@pytest.mark.parametrize("part,key", [
    ("temperature", "sources"), ("temperature", "max_disagreement_f"),
    ("temperature", "stale_after"), ("heat_if_all", "coldest_below_f"),
    ("stop_if_any", "coldest_above_f"), ("stop_if_any", "any_sensor_above_f"),
    ("require_production", "source"), ("require_production", "above_volts"),
    ("require_production", "stale_after"), ("limits", "max_run_per_day"),
    ("limits", "cooldown"), ("preheat", "lead"), ("preheat", "soc"),
    ("preheat", "soc_above_pct"), ("preheat", "forecast")])
def test_a_battery_heater_missing_a_nested_key_is_refused(part, key):
    assert key in heater_refused(**without(part, key))


@pytest.mark.parametrize("part", [
    "temperature", "heat_if_all", "stop_if_any", "require_production", "limits",
    "preheat"])
def test_an_unknown_key_in_any_block_is_refused(part):
    assert "colour" in heater_refused(**with_part(part, colour="red"))


@pytest.mark.parametrize("part", [
    "temperature", "heat_if_all", "stop_if_any", "require_production", "limits",
    "preheat"])
def test_a_block_that_is_not_a_mapping_is_refused(part):
    assert part in heater_refused(**{part: "yes"})


def test_an_unknown_key_at_the_top_is_refused():
    assert "colour" in heater_refused(colour="red")


def test_an_unknown_key_in_the_preheat_soc_or_forecast_is_refused():
    assert "colour" in heater_refused(**with_preheat("soc", colour="red"))
    assert "colour" in heater_refused(**with_preheat("forecast", colour="red"))


@pytest.mark.parametrize("sources", [[], None, "pack1"])
def test_a_heater_with_no_temperature_sources_is_refused(sources):
    assert "sources" in heater_refused(
        **with_part("temperature", sources=sources))


@pytest.mark.parametrize("source", [
    {"temperature": dict(HEATER["temperature"], sources=[
        {"device": "other", "field": "temp_1"}])},
    with_part("require_production",
              source={"device": "other", "field": "pv_volts"}),
    with_preheat("soc", sources=[{"device": "other",
                                  "field": "state_of_charge_pct"}]),
    with_preheat("forecast", source={"device": "other",
                                     "field": "shortwave_wm2"}),
], ids=["temperature", "production", "charge", "forecast"])
def test_every_source_on_a_device_nothing_writes_is_refused(source):
    assert "other" in heater_refused(**source)


def test_a_preheat_with_no_charge_sources_is_refused():
    assert "sources" in heater_refused(**with_preheat("soc", sources=[]))


def test_on_stale_data_must_be_one_of_the_two_answers():
    assert "on_stale_data" in heater_refused(on_stale_data="guess")
    assert heater(on_stale_data="deny")["on_stale_data"] == "deny"


def test_a_fallback_source_nothing_reads_is_refused():
    assert "fallback_sources" in heater_refused(**with_part(
        "temperature",
        fallback_sources=[{"device": "pack1", "field": "temp_1"}]))


def test_a_heater_must_stop_warmer_than_it_starts():
    assert "coldest_above_f" in heater_refused(
        stop_if_any={"coldest_above_f": 41.0, "any_sensor_above_f": 104.0})


def test_the_hard_stop_must_sit_above_the_working_stop():
    assert "any_sensor_above_f" in heater_refused(
        stop_if_any={"coldest_above_f": 50.0, "any_sensor_above_f": 50.0})


def test_a_threshold_that_is_not_a_number_is_refused():
    assert "coldest_below_f" in heater_refused(
        heat_if_all={"coldest_below_f": "cold"})
    assert "coldest_below_f" in heater_refused(
        heat_if_all={"coldest_below_f": float("nan")})


def test_a_disagreement_limit_of_zero_is_refused():
    assert "max_disagreement_f" in heater_refused(
        **with_part("temperature", max_disagreement_f=0))


def test_heating_with_no_production_gate_is_refused():
    """It would run all night, which is the one thing it must not do."""
    assert "require_production" in heater_refused(
        **with_part("require_production", enabled=False))


def test_a_production_gate_enable_that_is_not_a_yes_or_no_is_refused():
    assert "enabled" in heater_refused(
        **with_part("require_production", enabled="true"))


def test_a_cap_of_zero_is_refused():
    assert "max_run_per_day" in heater_refused(
        **with_part("limits", max_run_per_day=0))


def test_a_cap_longer_than_a_day_is_refused():
    assert "max_run_per_day" in heater_refused(
        **with_part("limits", max_run_per_day="25h"))


def test_a_negative_cooldown_is_refused():
    assert "cooldown" in heater_refused(**with_part("limits", cooldown=-1))


def test_a_heater_with_a_readback_nothing_acts_on_is_refused():
    assert "readback" in heater_refused(readback={"source": "gpio", "pin": 5})


def test_a_preheat_lead_of_zero_is_refused():
    assert "lead" in heater_refused(**with_preheat(lead=0))


@pytest.mark.parametrize("floor", [-1, 100, 101])
def test_a_charge_floor_outside_a_percentage_is_refused(floor):
    assert "soc_above_pct" in heater_refused(**with_preheat(soc_above_pct=floor))


def test_a_forecast_threshold_below_zero_is_refused():
    assert "above_wm2" in heater_refused(**with_preheat("forecast",
                                                        above_wm2=-1))


def test_a_forecast_that_could_be_about_an_earlier_sunrise_is_refused():
    """The reading says nothing about which sunrise it describes. Its limit
    plus the lead must stay under a day, or one taken just after yesterday's
    sunrise would pass as a forecast for this morning."""
    assert "stale_after" in heater_refused(**with_preheat(
        "forecast", stale_after="22h"))
    assert heater(**with_preheat("forecast", stale_after="21h"))


def test_a_preheat_enable_that_is_not_a_yes_or_no_is_refused():
    assert "enabled" in heater_refused(**with_preheat(enabled="false"))


def test_a_floor_source_is_primary_unless_marked_fallback():
    floor = parse()["shed_ladder"]["floor"]
    assert floor["sources"][0]["fallback"] is False


def test_a_fallback_floor_source_is_read_as_one():
    ladder = dict(LADDER, floor={"sources": [
        LADDER["floor"]["sources"][0],
        {"device": "mppt", "field": "battery_volts",
         "shed_below": 12.6, "restore_above": 13.0, "fallback": True}]})
    sources = parse(shed_ladder=ladder)["shed_ladder"]["floor"]["sources"]
    assert [s["fallback"] for s in sources] == [False, True]


def test_a_fallback_that_is_not_true_or_false_is_refused():
    broken = dict(LADDER, floor={"sources": [
        dict(LADDER["floor"]["sources"][0], fallback="yes")]})
    assert "fallback" in refused(shed_ladder=broken)


def test_a_floor_of_only_fallback_sources_is_refused():
    """A fallback stands in for a source that cannot be read. With nothing
    to stand in for, the word means nothing and somebody meant something
    else."""
    broken = dict(LADDER, floor={"sources": [
        dict(LADDER["floor"]["sources"][0], fallback=True)]})
    assert "fallback" in refused(shed_ladder=broken)


# -- the load meter -----------------------------------------------------------

METER = {
    "shunt": {"device": "shunt", "field": "shunt_amps"},
    "charge": [{"device": "mppt", "field": "battery_amps"}],
    "wired_around": ["cameras"],
    "state_file": "/var/lib/monitoring/loads.json",
}


def meter_node(**changes):
    node = FakeNode({"cameras": CAMERAS}, devices=("bms", "mppt", "shunt"))
    raw = dict(METER, **changes)
    node.control["meter"] = {k: v for k, v in raw.items() if v is not None}
    return node


def test_a_node_with_no_meter_measures_nothing():
    assert spec.load_meter(FakeNode({"cameras": CAMERAS}), {"cameras": {}}) \
        is None


def test_the_meter_block_parses():
    assert spec.load_meter(meter_node(), {"cameras": {}}) == dict(
        METER, running_undriven=[])


@pytest.mark.parametrize("changes, words", [
    ({"shunt": {"device": "nowhere", "field": "shunt_amps"}}, "nowhere"),
    ({"charge": []}, "charge"),
    ({"charge": None}, "charge"),
    ({"wired_around": ["recorder"]}, "wired_around"),
    ({"state_file": "loads.json"}, "absolute"),
    ({"cadence": "1m"}, "cadence"),
])
def test_a_meter_block_that_could_not_measure_honestly_is_refused(
        changes, words):
    with pytest.raises(spec.SpecError) as raised:
        spec.load_meter(meter_node(**changes), {"cameras": {}})
    assert words in str(raised.value)


def test_a_meter_with_no_load_wired_around_parses():
    node = meter_node(wired_around=None)
    assert spec.load_meter(node, {"cameras": {}})["wired_around"] == []


def test_a_meter_may_name_a_load_the_node_file_disables():
    """Disabled for a season, it is still wired around its relay."""
    assert spec.load_meter(meter_node(), {})["wired_around"] == ["cameras"]


def test_a_disabled_load_whose_fail_safe_runs_it_is_listed_as_running():
    """Its draw would otherwise be read as part of the base load."""
    node = meter_node(wired_around=None)
    assert spec.load_meter(node, {})["running_undriven"] == ["cameras"]


def test_a_disabled_load_wired_around_its_relay_is_part_of_the_base_load():
    assert spec.load_meter(meter_node(), {})["running_undriven"] == []


# -- the shunt reset detector ---------------------------------------------

RESYNC = {
    "sources": {
        "shunt_soc": {"device": "shunt", "field": "state_of_charge_pct"},
        "shunt_volts": {"device": "shunt", "field": "shunt_volts"},
        "shunt_amps": {"device": "shunt", "field": "shunt_amps"},
        "pack_soc": {"device": "bms", "field": "state_of_charge_pct"},
    },
    "volts_above": 14.0,
    "amps_within": 1.0,
    "pack_soc_at_least": 100,
    "shunt_soc_below": 99,
    "hold": "5m",
    "stale_after": "3m",
}


def resync_node(**changes):
    node = FakeNode({"cameras": CAMERAS}, devices=("bms", "mppt", "shunt"))
    raw = dict(RESYNC, **changes)
    node.control["resync"] = {k: v for k, v in raw.items() if v is not None}
    return node


def test_a_node_with_no_resync_checks_nothing():
    assert spec.load_resync(FakeNode({"cameras": CAMERAS})) is None


def test_the_resync_block_parses():
    parsed = spec.load_resync(resync_node())
    assert parsed["shunt_soc"] == RESYNC["sources"]["shunt_soc"]
    assert parsed["pack_soc"] == RESYNC["sources"]["pack_soc"]
    assert parsed["volts_above"] == 14.0
    assert parsed["pack_soc_at_least"] == 100.0
    assert parsed["hold"] == 300.0
    assert parsed["stale_after"] == 180.0


@pytest.mark.parametrize("changes, words", [
    ({"volts_above": None}, "volts_above"),
    ({"hold": None}, "hold"),
    ({"hold": "-5m"}, "hold"),
    ({"hold": "0s"}, "hold"),
    ({"hold": "3m"}, "stale_after"),
    ({"hold": "2m"}, "stale_after"),
    ({"pack_soc_at_least": 10}, "pack_soc_at_least"),
    ({"pack_soc_at_least": 1000}, "pack_soc_at_least"),
    ({"stale_after": "0s"}, "stale_after"),
    ({"amps_within": -1}, "amps_within"),
    ({"shunt_soc_below": 0}, "shunt_soc_below"),
    ({"shunt_soc_below": 101}, "shunt_soc_below"),
    ({"volts_above": True}, "volts_above"),
    ({"write": True}, "write"),
    ({"sources": dict(RESYNC["sources"],
                      pack_soc={"device": "nowhere",
                                "field": "state_of_charge_pct"})},
     "nowhere"),
    ({"sources": {k: v for k, v in RESYNC["sources"].items()
                  if k != "shunt_volts"}}, "shunt_volts"),
])
def test_a_resync_block_that_could_not_decide_honestly_is_refused(
        changes, words):
    with pytest.raises(spec.SpecError) as raised:
        spec.load_resync(resync_node(**changes))
    assert words in str(raised.value)


PACKS = [{"name": "chins", "capacity_ah": 320, "monitored": True},
         {"name": "a", "capacity_ah": 100, "monitored": False},
         {"name": "b", "capacity_ah": 100, "monitored": False}]


def ceiling_node(packs=PACKS, **changes):
    node = resync_node(**changes)
    node.battery = {"packs": packs}
    return node


def test_the_ceiling_comes_from_the_battery_blocks_packs():
    parsed = spec.load_resync(ceiling_node())
    assert parsed["ceiling"] == {"monitored_ah": 320.0, "others_ah": 200.0,
                                 "margin_pct": 2.0}


def test_a_node_whose_packs_do_not_say_which_is_monitored_has_no_ceiling():
    unmonitored = [dict(pack, monitored=False) for pack in PACKS]
    assert spec.load_resync(ceiling_node(unmonitored))["ceiling"] is None
    assert spec.load_resync(resync_node())["ceiling"] is None


@pytest.mark.parametrize("bad", [0, -5, "x", True, None])
def test_a_pack_with_no_usable_capacity_leaves_no_ceiling(bad):
    packs = [dict(PACKS[0]), dict(PACKS[1], capacity_ah=bad)]
    assert spec.load_resync(ceiling_node(packs))["ceiling"] is None


def test_the_ceiling_margin_can_be_set_and_is_checked():
    assert spec.load_resync(ceiling_node(ceiling_margin_pct=5))[
        "ceiling"]["margin_pct"] == 5.0
    for bad in (-1, 51, True, "2"):
        with pytest.raises(spec.SpecError):
            spec.load_resync(ceiling_node(ceiling_margin_pct=bad))


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_pack_capacity_that_is_not_finite_leaves_no_ceiling(bad):
    packs = [dict(PACKS[0]), dict(PACKS[1], capacity_ah=bad)]
    assert spec.load_resync(ceiling_node(packs))["ceiling"] is None


def test_a_second_monitored_pack_leaves_no_ceiling():
    packs = [dict(PACKS[0]), dict(PACKS[1], monitored=True), dict(PACKS[2])]
    assert spec.load_resync(ceiling_node(packs))["ceiling"] is None


@pytest.mark.parametrize("bad", [-1, 51, True, "2"])
def test_a_bad_ceiling_margin_is_refused_even_with_no_battery_block(bad):
    with pytest.raises(spec.SpecError):
        spec.load_resync(resync_node(ceiling_margin_pct=bad))


@pytest.mark.parametrize("battery", [None, [], "packs", 5,
                                     {"packs": "x"}, {"packs": []},
                                     {"packs": ["x"]}, {"packs": [None]}])
def test_a_battery_block_that_is_not_a_list_of_packs_leaves_no_ceiling(battery):
    node = resync_node()
    node.battery = battery
    assert spec.load_resync(node)["ceiling"] is None


def test_a_load_name_cannot_start_with_an_underscore(tmp_path):
    from monitoring import config
    from monitoring import drivers as driver_registry
    from tests.test_control_cli import NODE_HEADER, LADDER
    path = tmp_path / "node.yaml"
    path.write_text(NODE_HEADER + "control:\n  enabled: true\n"
                    "  relay_trigger: high\n  loads:\n    _guard:\n"
                    "      type: dc_branch\n      control_pin: 23\n"
                    "      polarity: energize_to_shed\n" + LADDER)
    node = config.load(str(path), known_drivers=driver_registry.names())
    with pytest.raises(spec.SpecError):
        spec.load_control(node)


def test_a_clamp_takes_a_request_file_and_a_default_retry():
    parsed = spec.load_resync(ceiling_node(
        clamp={"request_file": "/run/x/request.json"}))
    assert parsed["clamp"] == {"request_file": "/run/x/request.json",
                               "retry": 3600.0}
    assert spec.load_resync(ceiling_node())["clamp"] is None


@pytest.mark.parametrize("clamp", [
    {}, {"request_file": "relative.json"}, {"request_file": 5},
    {"request_file": "/x", "retry": 0}, {"request_file": "/x", "other": 1},
    "yes"])
def test_a_clamp_with_wrong_settings_is_refused(clamp):
    with pytest.raises(spec.SpecError):
        spec.load_resync(ceiling_node(clamp=clamp))


def test_a_clamp_needs_a_ceiling_to_ask_for():
    with pytest.raises(spec.SpecError):
        spec.load_resync(resync_node(clamp={"request_file": "/x"}))


def test_a_sync_takes_a_request_file_and_a_default_retry():
    parsed = spec.load_resync(resync_node(
        sync={"request_file": "/run/x/request.json"}))
    assert parsed["sync"] == {"request_file": "/run/x/request.json",
                              "retry": 3600.0}
    assert spec.load_resync(resync_node())["sync"] is None


@pytest.mark.parametrize("sync", [
    {}, {"request_file": "relative.json"}, {"request_file": 5},
    {"request_file": "/x", "retry": 0}, {"request_file": "/x", "other": 1},
    "yes"])
def test_a_sync_with_wrong_settings_is_refused(sync):
    with pytest.raises(spec.SpecError):
        spec.load_resync(resync_node(sync=sync))


def test_a_sync_needs_no_ceiling():
    parsed = spec.load_resync(resync_node(sync={"request_file": "/x"}))
    assert parsed["ceiling"] is None


def test_a_clamp_and_a_sync_must_share_one_request_file():
    with pytest.raises(spec.SpecError, match="same request_file"):
        spec.load_resync(ceiling_node(clamp={"request_file": "/a"},
                                      sync={"request_file": "/b"}))
    parsed = spec.load_resync(ceiling_node(clamp={"request_file": "/a"},
                                           sync={"request_file": "/a"}))
    assert parsed["sync"]["request_file"] == "/a"


def test_a_cell_spread_source_and_its_limit_parse_together():
    sources = dict(RESYNC["sources"], cell_spread={"device": "bms",
                                                  "field": "cell_spread_volts"})
    parsed = spec.load_resync(resync_node(sources=sources, spread_below=0.03))
    assert parsed["cell_spread"] == {"device": "bms",
                                     "field": "cell_spread_volts"}
    assert parsed["spread_below"] == 0.03
    assert "cell_spread" not in spec.load_resync(resync_node())


@pytest.mark.parametrize("sources, limit", [
    (True, None), (None, 0.03), (True, 0), (True, 2), (True, "wide")])
def test_a_cell_spread_without_its_limit_or_with_a_bad_one_is_refused(
        sources, limit):
    named = dict(RESYNC["sources"])
    if sources:
        named["cell_spread"] = {"device": "bms", "field": "cell_spread_volts"}
    changes = {"sources": named}
    if limit is not None:
        changes["spread_below"] = limit
    with pytest.raises(spec.SpecError):
        spec.load_resync(resync_node(**changes))


# -- auto off ---------------------------------------------------------------

def test_auto_off_names_the_loads_it_follows_and_takes_the_usual_times():
    out = parse(auto_off={"follows": ["near", "far"]})
    assert out["auto_off"] == {"follows": ["near", "far"],
                               "min_gap": 7200.0, "lead": 120.0}


def test_auto_off_times_can_be_set():
    out = parse(auto_off={"follows": ["near"], "min_gap": "3h", "lead": "5m"})
    assert out["auto_off"]["min_gap"] == 10800.0
    assert out["auto_off"]["lead"] == 300.0


@pytest.mark.parametrize("block", [
    {}, {"follows": []}, {"follows": "near"}, {"follows": [1]},
    {"follows": ["cameras"]}, {"follows": ["near"], "gap": "2h"},
    {"follows": ["near"], "min_gap": 0}, "near",
])
def test_a_damaged_auto_off_block_is_refused(block):
    refused(auto_off=block)

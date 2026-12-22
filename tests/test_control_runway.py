"""The look-ahead over the days of sun: stretches, projection, the choice."""

import datetime
import zoneinfo

import pytest

from monitoring.control import runway

ZONE = zoneinfo.ZoneInfo("America/Chicago")


def at(day, hour, minute=0):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=ZONE)


RISE, SET = at(10, 7), at(10, 17)
SPEC = {"bank_ah": 100.0, "volts": 10.0, "panel_wh_per_wh_m2": 1.0,
        "panel_loss_wh_per_day": 0.0, "floor_pct": 30.0, "margin_pct": 5.0}


def estimate(*rates, **extra):
    out = {"est_ah_normal": rates[0]}
    for level, rate in enumerate(rates[1:], 1):
        out["est_ah_%d" % level] = rate
        out["est_text_%d" % level] = "Level %d" % level
    out.update(extra)
    return out


def forecast(left, one, two, whole=None):
    return {"left_today_wh_m2": left,
            "today_wh_m2": left if whole is None else whole,
            "day1_wh_m2": one, "day2_wh_m2": two}


# -- the stretches ----------------------------------------------------------

def test_from_before_sunrise_a_night_comes_first():
    legs = runway.stretches(at(10, 5), RISE, SET, 1)
    assert legs[0] == ("night", pytest.approx(2.0), -1)
    assert legs[1] == ("day", pytest.approx(10.0), 0)


def test_from_midday_only_the_rest_of_the_daylight_remains():
    legs = runway.stretches(at(10, 12), RISE, SET, 0)
    assert legs[0] == ("day", pytest.approx(5.0), 0)
    assert legs[1] == ("night", pytest.approx(14.0), 0)


def test_from_the_evening_the_night_runs_to_the_next_sunrise():
    legs = runway.stretches(at(10, 20), RISE, SET, 0)
    assert legs == [("night", pytest.approx(11.0), 0)]


def test_each_later_day_is_the_first_day_moved_by_whole_days():
    legs = runway.stretches(at(10, 12), RISE, SET, 2)
    assert [(kind, day) for kind, _, day in legs] == [
        ("day", 0), ("night", 0), ("day", 1), ("night", 1), ("day", 2),
        ("night", 2)]
    assert legs[2][1] == pytest.approx(10.0)


# -- the projection ---------------------------------------------------------

def test_with_no_sun_the_charge_falls_by_the_rate_over_each_night_and_day():
    legs = runway.stretches(at(10, 12), RISE, SET, 1)
    points = runway.project(80.0, 100.0, [0.0, 0.0], 24.0, legs)
    # Day 0 has 5 h daylight and 14 h night before the next sunrise: 19 h at
    # 1 Ah per hour. The next full day costs another 24.
    assert points == [pytest.approx(61.0), pytest.approx(37.0)]


def test_a_day_of_sun_is_added_over_its_daylight():
    legs = runway.stretches(at(10, 12), RISE, SET, 1)
    points = runway.project(50.0, 100.0, [0.0, 30.0], 24.0, legs)
    # 50 - 19 = 31 at the first sunrise. Day 1: +30 solar -10 load -14 night.
    assert points == [pytest.approx(31.0), pytest.approx(37.0)]


def test_a_full_bank_wastes_the_surplus_of_a_bright_day():
    legs = runway.stretches(at(10, 12), RISE, SET, 1)
    points = runway.project(100.0, 100.0, [500.0, 500.0], 24.0, legs)
    # Full at the end of each day's light, then the night takes 14 hours.
    assert points == [pytest.approx(86.0), pytest.approx(86.0)]


def test_a_bank_the_load_would_run_empty_reads_empty_and_not_negative():
    legs = runway.stretches(at(10, 12), RISE, SET, 1)
    points = runway.project(10.0, 100.0, [0.0, 0.0], 240.0, legs)
    assert points == [0.0, 0.0]


# -- the levels -------------------------------------------------------------

def test_the_levels_come_from_the_estimate_in_order():
    assert runway.levels_from(estimate(90.0, 60.0, 40.0)) == [90.0, 60.0, 40.0]


def test_the_levels_stop_at_the_first_one_missing():
    got = {"est_ah_normal": 90.0, "est_ah_2": 40.0}
    assert runway.levels_from(got) == [90.0]


def test_an_estimate_without_levels_gives_none():
    assert runway.levels_from({}) == []


# -- the plan ---------------------------------------------------------------

def plan(charge, wh, rates=(48.0, 24.0, 12.0), spec=SPEC):
    return runway.plan(spec, charge, wh, estimate(*rates), at(10, 12), RISE,
                       SET)


def test_with_sun_enough_nothing_needs_shedding():
    got = plan(90.0, forecast(300.0, 800.0, 800.0))
    assert got["runway_pick"] == 0.0 and got["runway_shortfall"] == 0.0
    assert got["runway_pick_text"] == "Nothing shed"


def test_poor_sun_picks_the_lightest_level_that_keeps_the_floor():
    got = plan(90.0, forecast(0.0, 0.0, 0.0))
    assert got["runway_shortfall"] == 0.0
    assert got["runway_pick"] == 2.0
    assert got["runway_pick_text"] == "Level 2"
    assert got["runway_low_pct_normal"] < 35.0
    assert got["runway_low_pct_1"] < 35.0
    assert got["runway_low_pct_2"] >= 35.0


def test_the_pick_keeps_the_floor_and_the_margin_not_just_the_floor():
    got = plan(90.0, forecast(0.0, 0.0, 0.0), rates=(48.0, 20.8))
    # Level 1 ends the stretch near 32 percent: above the floor of 30 and
    # under floor plus margin, so it does not hold.
    assert 30.0 < got["runway_low_pct_1"] < 35.0
    assert got["runway_shortfall"] == 1.0


def test_when_no_level_holds_the_deepest_is_picked_and_a_shortfall_said():
    got = plan(40.0, forecast(0.0, 0.0, 0.0), rates=(48.0, 36.0, 30.0))
    assert got["runway_shortfall"] == 1.0
    assert got["runway_pick"] == 2.0


def test_the_solar_amp_hours_are_published_for_each_day():
    got = plan(60.0, forecast(100.0, 200.0, 300.0))
    assert [got["runway_solar_ah_%d" % day] for day in range(3)] == [
        10.0, 20.0, 30.0]


def test_the_charge_used_is_published():
    assert plan(61.5, forecast(0, 0, 0))["runway_charge_pct"] == 61.5


@pytest.mark.parametrize("wh", [
    {"left_today_wh_m2": 1.0, "today_wh_m2": 1.0, "day1_wh_m2": 1.0},
    {"left_today_wh_m2": 1.0, "today_wh_m2": 1.0, "day1_wh_m2": None,
     "day2_wh_m2": 1.0},
    {"left_today_wh_m2": float("nan"), "today_wh_m2": 1.0,
     "day1_wh_m2": 1.0, "day2_wh_m2": 1.0},
    {"left_today_wh_m2": 1.0, "day1_wh_m2": 1.0, "day2_wh_m2": 1.0},
])
def test_a_forecast_with_a_day_missing_gives_no_plan(wh):
    assert plan(60.0, wh) == {}


def test_an_estimate_without_levels_gives_no_plan():
    got = runway.plan(SPEC, 60.0, forecast(1, 1, 1), {}, at(10, 12), RISE, SET)
    assert got == {}


# -- the node file's block ----------------------------------------------------

class Device:
    def __init__(self, name, driver="other", params=None, enabled=True):
        self.name, self.driver = name, driver
        self.params = params or {}
        self.enabled = enabled


class Node:
    def __init__(self, runway, devices=None, battery=None):
        self.control = {} if runway is None else {"runway": runway}
        self.devices = devices if devices is not None else [
            Device("bms"), Device("shunt"),
            Device("forecast", "open_meteo", {"days": 2})]
        self.battery = {"bank_capacity_ah": 520} if battery is None \
            else battery


BLOCK = {"forecast": {"device": "forecast"},
         "sources": {"pack_soc": {"device": "bms", "field": "soc"}},
         "panel_wh_per_wh_m2": 0.4}


def load(block=BLOCK, **node):
    from monitoring.control import spec
    return spec.load_runway(Node(block, **node))


def with_(**changes):
    return dict(BLOCK, **changes)


def test_a_node_without_a_runway_block_has_none():
    assert load(None) is None


def test_a_runway_block_takes_its_defaults():
    got = load()
    assert (got["floor_pct"], got["margin_pct"], got["volts"]) == (30, 5, 13.2)
    assert got["stale_after"] == 3 * 3600 and got["charge_stale_after"] == 180
    assert got["bank_ah"] == 520.0 and got["forecast"] == "forecast"


@pytest.mark.parametrize("block", [
    with_(colour="red"),
    with_(sources={}),
    with_(sources={"bank": {"device": "bms", "field": "soc"}}),
    with_(sources={"pack_soc": {"device": "nowhere", "field": "soc"}}),
    with_(forecast={"device": "nowhere"}),
    with_(panel_wh_per_wh_m2=0),
    with_(panel_wh_per_wh_m2=21),
    with_(volts=9),
    with_(floor_pct=-1),
    with_(floor_pct=70, margin_pct=30),
    with_(stale_after=0),
])
def test_a_runway_block_with_wrong_settings_is_refused(block):
    from monitoring.control import spec
    with pytest.raises(spec.SpecError):
        load(block)


@pytest.mark.parametrize("missing", ["forecast", "sources",
                                     "panel_wh_per_wh_m2"])
def test_a_runway_block_needs_its_three_main_keys(missing):
    from monitoring.control import spec
    block = {key: value for key, value in BLOCK.items() if key != missing}
    with pytest.raises(spec.SpecError):
        load(block)


def test_the_forecast_device_has_to_read_the_days_ahead():
    from monitoring.control import spec
    for params in ({}, {"days": 1}, {"days": True}):
        devices = [Device("bms"), Device("forecast", "open_meteo", params)]
        with pytest.raises(spec.SpecError):
            load(devices=devices)
    with pytest.raises(spec.SpecError):
        load(devices=[Device("bms"), Device("forecast", "other",
                                            {"days": 2})])


def test_the_percentage_needs_the_banks_capacity():
    from monitoring.control import spec
    with pytest.raises(spec.SpecError):
        load(battery={})


def test_a_daily_loss_comes_off_each_days_solar_and_never_below_zero():
    spec = dict(SPEC, panel_loss_wh_per_day=150.0)
    got = plan(60.0, forecast(300.0, 200.0, 100.0, whole=300.0), spec=spec)
    assert [got["runway_solar_ah_%d" % day] for day in range(3)] == [
        15.0, 5.0, 0.0]


def test_todays_loss_is_taken_only_for_the_share_of_the_day_still_to_come():
    spec = dict(SPEC, panel_loss_wh_per_day=200.0)
    got = plan(60.0, forecast(100.0, 0.0, 0.0, whole=400.0), spec=spec)
    # A quarter of today's light is left, so a quarter of the loss: 50 of 100.
    assert got["runway_solar_ah_0"] == pytest.approx(5.0)


def test_a_loss_setting_is_read_and_defaults_to_none():
    assert load()["panel_loss_wh_per_day"] == 0
    assert load(with_(panel_loss_wh_per_day=500))["panel_loss_wh_per_day"] \
        == 500


@pytest.mark.parametrize("loss", [-1, 5001, "much"])
def test_a_loss_setting_that_makes_no_sense_is_refused(loss):
    from monitoring.control import spec
    with pytest.raises(spec.SpecError):
        load(with_(panel_loss_wh_per_day=loss))

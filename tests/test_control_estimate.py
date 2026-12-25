"""The day estimate: what a day as long as today's would use at each shed
level, from the figures the load meter keeps."""

import datetime

import pytest

from monitoring.control import estimate

TZ = datetime.timezone(datetime.timedelta(hours=-6))


def _day(hour, minute=0, second=0, offset=0, zone=TZ):
    return (datetime.datetime(2026, 11, 14, hour, minute, second, tzinfo=zone)
            + datetime.timedelta(days=offset))


# Sunrise and sunset sit between two samples, so each edge is counted once.
SUNS = [{"sunrise": _day(6, 32, 30, d), "sunset": _day(17, 17, 30, d)}
        for d in (-1, 0, 1)]

NOON = _day(12)

CLOCK = {"type": "clock", "on_from": 300, "on_to": 1320}
SOLAR = {"type": "solar", "on_windows": [
    {"from": ("sunrise", datetime.timedelta(hours=-1)),
     "to": ("sunrise", datetime.timedelta(hours=2))},
    {"from": ("sunset", datetime.timedelta(hours=-2)),
     "to": ("sunset", datetime.timedelta(hours=1))}]}
NEVER = {"type": "never"}


def tiers(*schedules):
    return [{"below_pct": 50 - 10 * i, "schedule": s}
            for i, s in enumerate(schedules)]


def branch(*schedules):
    return {"type": "dc_branch", "shed_ladder": {"tiers": tiers(*schedules)}}


LOADS = {"cameras": branch(CLOCK, SOLAR, NEVER)}

RESULTS = {
    "base": {"amps": 2.0, "at": 1.0},
    "cameras": {"day": {"amps": 4.0, "at": 1.0},
                "night": {"amps": 6.0, "at": 1.0}},
}


def describe(steps):
    return "steps %d" % len(steps)


def run(results=RESULTS, loads=LOADS, local_now=NOON, suns=SUNS, **kwargs):
    return estimate.day_estimate(results, loads, local_now, suns, describe,
                                 **kwargs)


def test_normal_runs_every_branch_all_day_on_top_of_the_base_load():
    # 24 h of base at 2 A, 10.75 h of day at 4 A and 13.25 h of night at 6 A.
    assert run()["est_ah_normal"] == pytest.approx(48 + 43 + 79.5)


def test_a_clock_step_runs_a_branch_only_inside_its_hours():
    # 05:00 to 22:00 holds the whole day and 6.25 h of night.
    assert run()["est_ah_1"] == pytest.approx(48 + 43 + 6.25 * 6)


def test_a_solar_step_runs_a_branch_only_inside_its_windows():
    # One hour of night and two of day in each window.
    assert run()["est_ah_2"] == pytest.approx(48 + 2 * 6 + 4 * 4)


def test_a_never_step_leaves_only_the_base_load():
    assert run()["est_ah_3"] == pytest.approx(48.0)


def test_the_length_of_the_day_is_published_in_hours():
    assert run()["est_day_hours"] == pytest.approx(10.75)


def test_each_scenario_is_named_by_the_description_of_its_steps():
    out = run()
    assert [out["est_text_%d" % k] for k in (1, 2, 3)] == [
        "steps 1", "steps 2", "steps 3"]
    assert "est_text_normal" not in out


def test_every_scenario_a_ladder_reaches_is_published_and_no_other():
    assert sorted(run()) == sorted([
        "est_ah_normal", "est_ah_1", "est_ah_2", "est_ah_3",
        "est_text_1", "est_text_2", "est_text_3", "est_day_hours"])


def test_a_branch_with_fewer_steps_stays_at_its_deepest():
    loads = {"cameras": branch(CLOCK, SOLAR, NEVER),
             "far": branch(CLOCK, NEVER)}
    results = dict(RESULTS, far={"day": {"amps": 1.0, "at": 1.0},
                                 "night": {"amps": 1.0, "at": 1.0}})
    out = run(results, loads)
    # Deepest for the cameras is the base load alone, and for the far
    # branch it is off, so the third scenario is the base load alone.
    assert out["est_ah_3"] == pytest.approx(48.0)
    # At the second scenario the far branch is already off.
    assert out["est_ah_2"] == pytest.approx(48 + 2 * 6 + 4 * 4)
    # At the first, the far branch runs its 17 hours at 1 A.
    assert out["est_ah_1"] == pytest.approx(48 + 43 + 6.25 * 6 + 17)


def test_a_scenario_is_named_by_the_first_branch_deep_enough_to_have_it():
    loads = {"cameras": branch(CLOCK), "far": branch(CLOCK, NEVER)}
    results = dict(RESULTS, far={"day": {"amps": 1.0, "at": 1.0},
                                 "night": {"amps": 1.0, "at": 1.0}})
    seen = []

    def spy(steps):
        seen.append(steps)
        return "text"
    out = estimate.day_estimate(results, loads, NOON, SUNS, spy)
    assert out["est_text_2"] == "text"
    assert [len(s) for s in seen] == [1, 2]


def test_a_key_other_than_day_or_night_is_not_a_figure():
    results = dict(RESULTS, cameras={"day": {"amps": 4.0, "at": 1.0},
                                     "other": {"amps": 9.0, "at": 1.0}})
    assert run(results)["est_ah_normal"] == pytest.approx(48 + 24 * 4)


def test_a_figure_for_night_alone_stands_for_the_day_too():
    results = dict(RESULTS, cameras={"night": {"amps": 6.0, "at": 1.0}})
    assert run(results)["est_ah_normal"] == pytest.approx(48 + 24 * 6)


def test_a_figure_for_day_alone_stands_for_the_night_too():
    results = dict(RESULTS, cameras={"day": {"amps": 4.0, "at": 1.0}})
    assert run(results)["est_ah_normal"] == pytest.approx(48 + 24 * 4)


@pytest.mark.parametrize("results", [
    {k: v for k, v in RESULTS.items() if k != "base"},
    {k: v for k, v in RESULTS.items() if k != "cameras"},
    dict(RESULTS, cameras={}),
    dict(RESULTS, cameras={"day": {"amps": "4"}, "night": {"amps": "6"}}),
    dict(RESULTS, cameras={"other": {"amps": 4.0, "at": 1.0}}),
    dict(RESULTS, cameras={"wet": {"amps": 4.0, "at": 1.0},
                           "dry": {"amps": 4.0, "at": 1.0}}),
    {},
    None,
])
def test_a_figure_not_yet_measured_means_no_estimate(results):
    assert run(results) == {}


def test_without_a_sun_there_is_no_estimate():
    assert run(suns=[]) == {}


def test_a_node_with_no_ladder_has_no_estimate():
    assert run(loads={"fan": {"type": "cpu_fan"}}) == {}


def test_a_branch_wired_around_its_relay_is_left_to_the_base_load():
    loads = dict(LOADS, nvr=branch(CLOCK))
    assert run(loads=loads, skip=("nvr",)) == run()


def test_a_branch_the_meter_cannot_measure_blocks_the_estimate():
    loads = dict(LOADS, nvr=branch(CLOCK))
    assert run(loads=loads) == {}


def test_irrigation_and_fans_are_not_part_of_the_estimate():
    loads = dict(LOADS, irrigation={"type": "sequenced_ac"},
                 fan={"type": "cpu_fan"})
    results = dict(RESULTS, irrigation={"wet": {"amps": 46.0, "at": 1.0}})
    assert run(results, loads) == run()


def test_a_day_the_clocks_change_has_the_hours_it_really_has():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        zone = zoneinfo.ZoneInfo("America/Chicago")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no zone database")
    spring = datetime.datetime(2026, 3, 8, 12, tzinfo=zone)
    suns = [{"sunrise": datetime.datetime(2026, 3, 8 + d, 7, 2, 30,
                                          tzinfo=zone),
             "sunset": datetime.datetime(2026, 3, 8 + d, 18, 47, 30,
                                         tzinfo=zone)} for d in (-1, 0, 1)]
    results = {"base": {"amps": 1.0, "at": 1.0},
               "cameras": {"day": {"amps": 0.0, "at": 1.0},
                           "night": {"amps": 0.0, "at": 1.0}}}
    out = run(results, local_now=spring, suns=suns)
    assert out["est_ah_normal"] == pytest.approx(23.0)


def test_a_later_step_that_permits_hours_an_earlier_one_forbids_does_not_win():
    early = {"type": "clock", "on_from": 360, "on_to": 1200}
    wide = {"type": "clock", "on_from": 300, "on_to": 1320}
    loads = {"cameras": branch(early, wide)}
    # Held at the second level, the branch runs only while both steps allow
    # it: 06:00 to 20:00, with 10.75 h of day and 3.25 h of night in it.
    assert run(loads=loads)["est_ah_2"] == pytest.approx(
        48 + 10.75 * 4 + 3.25 * 6)


UNDRIVEN = {"cameras_far": {"day": {"amps": 1.0, "at": 1.0},
                            "night": {"amps": 2.0, "at": 1.0}}}


def test_a_branch_the_node_file_turns_off_runs_all_day_at_every_level():
    results = dict(RESULTS, **UNDRIVEN)
    plain = run()
    out = run(results, undriven=("cameras_far",))
    extra = 10.75 * 1.0 + 13.25 * 2.0
    for key in ("est_ah_normal", "est_ah_1", "est_ah_2", "est_ah_3"):
        assert out[key] == pytest.approx(plain[key] + extra)


def test_a_branch_that_runs_with_no_figure_blocks_the_estimate():
    assert run(undriven=("cameras_far",)) == {}


def test_a_branch_wired_around_its_relay_is_not_counted_twice_as_undriven():
    results = dict(RESULTS, **UNDRIVEN)
    assert run(results, skip=("cameras_far",),
               undriven=("cameras_far",)) == run()


def _push(limit, auto_off=()):
    return {"limit": {name: {"level": level, "words": words}
                      for name, (level, words) in limit.items()},
            "auto_off": list(auto_off)}


def test_a_push_runs_a_limited_branch_only_where_its_level_lets_it():
    out = run(push=_push({"cameras": (2, "dawn and dusk only")}))
    # The base load, and the camera branch inside the second step's windows.
    assert out["est_ah_push"] == pytest.approx(48 + 2 * 6 + 4 * 4)


def test_a_push_that_turns_a_branch_off_leaves_the_base_load():
    out = run(push=_push({"cameras": (None, "Off")}))
    assert out["est_ah_push"] == pytest.approx(48.0)


def test_a_branch_the_push_does_not_limit_runs_all_day():
    out = run(push=_push({"other": (None, "Off")}),
              loads=dict(LOADS, other=branch(NEVER)),
              results=dict(RESULTS, other={"day": {"amps": 1.0, "at": 1.0},
                                           "night": {"amps": 1.0, "at": 1.0}}))
    assert out["est_ah_push"] == pytest.approx(48 + 43 + 79.5)


def test_the_push_scenario_is_named_by_its_limits():
    out = run(push=_push({"cameras": (2, "Dawn and dusk only")}))
    assert out["est_text_push"] == (
        "Push to top balance: cameras dawn and dusk only")


def test_no_push_scenario_is_published_without_a_push():
    assert "est_ah_push" not in run()
    assert "est_ah_push" not in run(push=None)
    assert "est_ah_push" not in run(push={"limit": {}, "auto_off": []})


def _recorder_loads(min_gap):
    loads = dict(LOADS)
    loads["nvr"] = dict(branch(), auto_off={
        "follows": ["cameras"], "min_gap": min_gap, "lead": 120.0})
    loads["nvr"]["shed_ladder"]["tiers"] = tiers(NEVER)
    return loads


def test_a_recorder_goes_off_in_a_gap_of_its_cameras_at_least_the_minimum():
    results = dict(RESULTS, nvr={"day": {"amps": 1.0, "at": 1.0},
                                 "night": {"amps": 1.0, "at": 1.0}})
    push = _push({"cameras": (2, "dawn and dusk only")}, ["nvr"])
    out = run(results, _recorder_loads(7200.0), push=push)
    # The cameras run 1 h of night and 2 h of day at dawn, and the same at
    # dusk. The recorder runs with them and is off in the gaps, all of which
    # are longer than two hours.
    assert out["est_ah_push"] == pytest.approx(
        48 + 2 * 6 + 4 * 4 + 2 * 1 + 4 * 1, abs=0.01)


def test_a_recorder_stays_on_when_the_gaps_are_shorter_than_the_minimum():
    results = dict(RESULTS, nvr={"day": {"amps": 1.0, "at": 1.0},
                                 "night": {"amps": 1.0, "at": 1.0}})
    push = _push({"cameras": (2, "dawn and dusk only")}, ["nvr"])
    out = run(results, _recorder_loads(86400.0), push=push)
    assert out["est_ah_push"] == pytest.approx(
        48 + 2 * 6 + 4 * 4 + 24 * 1 - 0, abs=0.01)

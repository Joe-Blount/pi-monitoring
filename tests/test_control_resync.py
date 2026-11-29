"""The reset detector: a full bank reads full in three places at once, and
holds, before the shunt's count is called due a reset."""

import pytest

from monitoring.control import resync

SPEC = {
    "shunt_soc": {"device": "shunt", "field": "state_of_charge_pct"},
    "shunt_volts": {"device": "shunt", "field": "shunt_volts"},
    "shunt_amps": {"device": "shunt", "field": "shunt_amps"},
    "pack_soc": {"device": "bms", "field": "state_of_charge_pct"},
    "volts_above": 14.0,
    "amps_within": 1.0,
    "pack_soc_at_least": 100.0,
    "shunt_soc_below": 99.0,
    "hold": 300.0,
    "stale_after": 180.0,
}


def readings(volts=14.3, amps=0.4, shunt_soc=96.0, pack_soc=100.0,
             shunt_age=20.0, pack_age=20.0):
    return {
        "shunt": {"fields": {"shunt_volts": volts, "shunt_amps": amps,
                             "state_of_charge_pct": shunt_soc},
                  "age_seconds": shunt_age},
        "bms": {"fields": {"state_of_charge_pct": pack_soc},
                "age_seconds": pack_age},
    }


def run(detector, seconds, start=0.0, step=10.0, **kwargs):
    mono = start
    while mono <= start + seconds:
        detector.observe(mono, 1.0e9 + mono, readings(**kwargs))
        mono += step
    return mono - step


def test_a_full_bank_is_not_due_until_it_has_held():
    detector = resync.Resync(SPEC)
    end = run(detector, 200)
    assert detector.fields(end)["resync_due"] == 0.0
    assert detector.fields(end)["resync_full_seconds"] == 200.0
    end = run(detector, 150, start=end + 10)
    assert detector.fields(end)["resync_due"] == 1.0


def test_the_moment_a_reset_became_due_is_published_and_kept():
    detector = resync.Resync(SPEC)
    end = run(detector, 400)
    assert detector.fields(end)["resync_due_at"] == 1.0e9 + 300.0
    detector.observe(end + 10, 1.0e9 + end + 10, readings(volts=13.2))
    out = detector.fields(end + 10)
    assert out["resync_due"] == 0.0
    assert out["resync_due_at"] == 1.0e9 + 300.0


def test_no_moment_is_published_before_a_reset_has_been_due():
    detector = resync.Resync(SPEC)
    assert "resync_due_at" not in detector.fields(0.0)


@pytest.mark.parametrize("change", [
    {"volts": 13.9},
    {"volts": 14.0},
    {"amps": 1.5},
    {"amps": -1.5},
    {"pack_soc": 99.0},
    {"shunt_age": 400.0},
    {"pack_age": 400.0},
])
def test_a_bank_that_does_not_read_full_is_never_due(change):
    detector = resync.Resync(SPEC)
    end = run(detector, 900, **change)
    assert detector.fields(end)["resync_due"] == 0.0
    assert detector.fields(end)["resync_full_seconds"] == 0.0


def test_a_shunt_that_already_reads_full_is_not_due():
    detector = resync.Resync(SPEC)
    end = run(detector, 900, shunt_soc=99.0)
    out = detector.fields(end)
    assert out["resync_due"] == 0.0
    assert out["resync_full_seconds"] == 900.0


def test_a_tail_current_either_way_is_within_the_limit():
    detector = resync.Resync(SPEC)
    end = run(detector, 400, amps=-0.8)
    assert detector.fields(end)["resync_due"] == 1.0


def test_one_reading_outside_a_limit_starts_the_hold_again():
    detector = resync.Resync(SPEC)
    end = run(detector, 250)
    detector.observe(end + 10, None, readings(amps=3.0))
    end = run(detector, 250, start=end + 20)
    assert detector.fields(end)["resync_due"] == 0.0
    assert detector.fields(end)["resync_full_seconds"] == 250.0


def _without(source, field=None):
    values = readings()
    if field is None:
        del values[source]
    else:
        del values[source]["fields"][field]
    return values


@pytest.mark.parametrize("make", [
    lambda: _without("bms"),
    lambda: _without("shunt"),
    lambda: _without("bms", "state_of_charge_pct"),
    lambda: _without("shunt", "state_of_charge_pct"),
    lambda: _without("shunt", "shunt_volts"),
    lambda: _without("shunt", "shunt_amps"),
    lambda: dict(readings(), bms={"fields": {"state_of_charge_pct": True},
                                  "age_seconds": 1.0}),
    lambda: dict(readings(), bms={"fields": {"state_of_charge_pct": "100"},
                                  "age_seconds": 1.0}),
    lambda: dict(readings(), bms={"fields": {"state_of_charge_pct": 100.0}}),
])
def test_a_reading_that_is_missing_or_not_a_number_is_never_full(make):
    detector = resync.Resync(SPEC)
    for mono in range(0, 900, 10):
        detector.observe(float(mono), 1.0e9 + mono, make())
    out = detector.fields(890.0)
    assert out["resync_full_seconds"] == 0.0
    assert out["resync_due"] == 0.0
    assert out["resync_readings_fresh"] == 0.0


def test_a_current_exactly_at_the_limit_still_reads_full():
    detector = resync.Resync(SPEC)
    end = run(detector, 400, amps=1.0)
    assert detector.fields(end)["resync_due"] == 1.0


def test_readings_that_are_fresh_are_published_as_fresh():
    detector = resync.Resync(SPEC)
    detector.observe(0.0, None, readings(volts=13.0))
    assert detector.fields(0.0)["resync_readings_fresh"] == 1.0
    detector.observe(10.0, None, readings(pack_age=400.0))
    assert detector.fields(10.0)["resync_readings_fresh"] == 0.0


def test_a_shunt_that_drops_under_its_limit_after_the_hold_is_due_at_once():
    detector = resync.Resync(SPEC)
    end = run(detector, 400, shunt_soc=99.0)
    assert detector.fields(end)["resync_due"] == 0.0
    detector.observe(end + 10, 1.0e9, readings(shunt_soc=98.0))
    assert detector.fields(end + 10)["resync_due"] == 1.0


def test_a_pass_the_detector_could_not_take_starts_the_hold_again():
    detector = resync.Resync(SPEC)
    end = run(detector, 400)
    detector.lost()
    out = detector.fields(end)
    assert out["resync_due"] == 0.0
    assert out["resync_full_seconds"] == 0.0
    assert out["resync_readings_fresh"] == 0.0


def test_a_gap_longer_than_a_reading_may_be_old_starts_the_hold_again():
    spec = dict(SPEC, hold=30.0, stale_after=10.0)
    fresh = dict(shunt_age=1.0, pack_age=1.0)
    detector = resync.Resync(spec)
    detector.observe(0.0, 1.0e9, readings(**fresh))
    detector.observe(60.0, 1.0e9 + 60.0, readings(**fresh))
    out = detector.fields(60.0)
    assert out["resync_readings_fresh"] == 1.0
    assert out["resync_due"] == 0.0
    assert out["resync_full_seconds"] == 0.0


def test_passes_close_enough_together_hold_the_bank_full_through_the_hold():
    spec = dict(SPEC, hold=30.0, stale_after=10.0)
    fresh = dict(shunt_age=1.0, pack_age=1.0)
    detector = resync.Resync(spec)
    for mono in (0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0):
        detector.observe(mono, 1.0e9 + mono, readings(**fresh))
    assert detector.fields(30.0)["resync_due"] == 1.0


def test_a_later_reset_is_published_with_its_own_moment():
    detector = resync.Resync(SPEC)
    end = run(detector, 400)
    assert detector.fields(end)["resync_due_at"] == 1.0e9 + 300.0
    detector.observe(end + 10, 1.0e9 + end + 10, readings(volts=13.2))
    end = run(detector, 400, start=end + 20)
    assert detector.fields(end)["resync_due"] == 1.0
    assert detector.fields(end)["resync_due_at"] == 1.0e9 + end - 100.0


def test_a_reset_due_before_the_clock_was_trusted_is_stamped_with_its_true_moment():
    detector = resync.Resync(SPEC)
    for mono in range(0, 400, 10):
        detector.observe(float(mono), None, readings())
    detector.observe(400.0, 2.0e9, readings())
    assert detector.fields(400.0)["resync_due_at"] == 2.0e9 - 100.0


CEILING = dict(SPEC, ceiling={"monitored_ah": 320.0, "others_ah": 200.0,
                              "margin_pct": 2.0})


def run_ceiling(detector, seconds, start=0.0, step=10.0, **kwargs):
    mono = start
    while mono <= start + seconds:
        detector.observe(mono, 1.0e9 + mono, readings(**kwargs))
        mono += step
    return mono - step


def test_the_ceiling_is_what_the_bank_holds_with_every_other_pack_full():
    detector = resync.Resync(CEILING)
    detector.observe(0.0, None, readings(pack_soc=50.0, shunt_soc=92.0))
    out = detector.fields(0.0)
    assert out["resync_ceiling_pct"] == pytest.approx(100.0 * 360.0 / 520.0)


def test_a_shunt_over_the_ceiling_for_the_hold_is_reported_over():
    detector = resync.Resync(CEILING)
    end = run_ceiling(detector, 200, volts=13.0, amps=-3.0, pack_soc=50.0,
                      shunt_soc=92.0)
    assert detector.fields(end)["resync_over_ceiling"] == 0.0
    end = run_ceiling(detector, 150, start=end + 10, volts=13.0, amps=-3.0,
                      pack_soc=50.0, shunt_soc=92.0)
    assert detector.fields(end)["resync_over_ceiling"] == 1.0


def test_a_shunt_within_the_margin_of_the_ceiling_is_not_over():
    detector = resync.Resync(CEILING)
    end = run_ceiling(detector, 400, pack_soc=50.0, shunt_soc=70.0)
    assert detector.fields(end)["resync_over_ceiling"] == 0.0
    end = run_ceiling(detector, 400, start=end + 10, pack_soc=50.0,
                      shunt_soc=71.5)
    assert detector.fields(end)["resync_over_ceiling"] == 1.0


def test_one_reading_back_under_the_ceiling_starts_the_hold_again():
    detector = resync.Resync(CEILING)
    end = run_ceiling(detector, 250, pack_soc=50.0, shunt_soc=92.0)
    detector.observe(end + 10, None, readings(pack_soc=50.0, shunt_soc=65.0))
    end = run_ceiling(detector, 250, start=end + 20, pack_soc=50.0,
                      shunt_soc=92.0)
    assert detector.fields(end)["resync_over_ceiling"] == 0.0


def test_a_stale_pack_reading_publishes_no_ceiling():
    detector = resync.Resync(CEILING)
    detector.observe(0.0, None, readings(pack_age=400.0, shunt_soc=92.0))
    assert "resync_ceiling_pct" not in detector.fields(0.0)
    assert "resync_over_ceiling" not in detector.fields(0.0)


def test_a_node_with_no_ceiling_publishes_none():
    detector = resync.Resync(SPEC)
    detector.observe(0.0, None, readings(pack_soc=50.0, shunt_soc=92.0))
    assert "resync_ceiling_pct" not in detector.fields(0.0)


def test_the_ceiling_never_passes_a_full_bank():
    detector = resync.Resync(CEILING)
    detector.observe(0.0, None, readings(pack_soc=100.0, shunt_soc=100.0))
    assert detector.fields(0.0)["resync_ceiling_pct"] == 100.0


def test_a_gap_between_passes_longer_than_a_reading_may_be_old_restarts_it():
    spec = dict(CEILING, hold=30.0, stale_after=10.0)
    fresh = dict(shunt_age=1.0, pack_age=1.0, pack_soc=50.0, shunt_soc=92.0)
    detector = resync.Resync(spec)
    detector.observe(0.0, None, readings(**fresh))
    detector.observe(60.0, None, readings(**fresh))
    assert detector.fields(60.0)["resync_over_ceiling"] == 0.0


@pytest.mark.parametrize("pack, expected", [(150.0, 100.0), (-20.0, 100.0 * 200.0 / 520.0)])
def test_a_pack_reading_out_of_range_is_held_to_the_ceilings_bounds(
        pack, expected):
    detector = resync.Resync(CEILING)
    detector.observe(0.0, None, readings(pack_soc=pack, shunt_soc=50.0))
    assert detector.fields(0.0)["resync_ceiling_pct"] == pytest.approx(expected)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_reading_that_is_not_finite_is_no_reading(bad):
    detector = resync.Resync(CEILING)
    for mono in range(0, 400, 10):
        detector.observe(float(mono), None, readings(pack_soc=bad))
    out = detector.fields(390.0)
    assert out["resync_readings_fresh"] == 0.0
    assert "resync_ceiling_pct" not in out
    detector = resync.Resync(CEILING)
    for mono in range(0, 400, 10):
        detector.observe(float(mono), None,
                         readings(pack_soc=50.0, shunt_soc=bad))
    assert "resync_over_ceiling" not in detector.fields(390.0)


def test_a_pass_with_a_stale_reading_starts_the_ceiling_hold_again():
    detector = resync.Resync(CEILING)
    end = run_ceiling(detector, 250, pack_soc=50.0, shunt_soc=92.0)
    detector.observe(end + 10, None,
                     readings(pack_soc=50.0, shunt_soc=92.0, pack_age=400.0))
    end = run_ceiling(detector, 250, start=end + 20, pack_soc=50.0,
                      shunt_soc=92.0)
    assert detector.fields(end)["resync_over_ceiling"] == 0.0


def test_a_pass_with_a_stale_reading_withdraws_the_ceiling_fields():
    detector = resync.Resync(CEILING)
    detector.observe(0.0, None, readings(pack_soc=50.0, shunt_soc=92.0))
    assert "resync_ceiling_pct" in detector.fields(0.0)
    detector.observe(10.0, None,
                     readings(pack_soc=50.0, shunt_soc=92.0, pack_age=400.0))
    out = detector.fields(10.0)
    assert "resync_ceiling_pct" not in out
    assert "resync_over_ceiling" not in out


def test_a_pass_the_detector_could_not_take_clears_the_ceiling_too():
    detector = resync.Resync(CEILING)
    end = run_ceiling(detector, 400, pack_soc=50.0, shunt_soc=92.0)
    assert detector.fields(end)["resync_over_ceiling"] == 1.0
    detector.lost()
    out = detector.fields(end)
    assert "resync_ceiling_pct" not in out
    detector.observe(end + 10, None,
                     readings(pack_soc=50.0, shunt_soc=92.0))
    assert detector.fields(end + 10)["resync_over_ceiling"] == 0.0


def test_the_ceiling_is_held_to_a_full_bank_above_a_full_pack():
    detector = resync.Resync(dict(CEILING, ceiling={
        "monitored_ah": 320.0, "others_ah": 0.0, "margin_pct": 2.0}))
    detector.observe(0.0, None, readings(pack_soc=120.0, shunt_soc=50.0))
    assert detector.fields(0.0)["resync_ceiling_pct"] == 100.0


@pytest.mark.parametrize("make", [
    lambda: _without("bms"),
    lambda: _without("shunt"),
    lambda: _without("shunt", "state_of_charge_pct"),
    lambda: _without("bms", "state_of_charge_pct"),
    lambda: dict(readings(), bms={"fields": {"state_of_charge_pct": True},
                                  "age_seconds": 1.0}),
    lambda: dict(readings(), bms={"fields": {"state_of_charge_pct": "50"},
                                  "age_seconds": 1.0}),
    lambda: dict(readings(), bms={"fields": {"state_of_charge_pct": 50.0}}),
])
def test_a_ceiling_is_never_drawn_from_a_reading_that_is_missing_or_not_one(
        make):
    detector = resync.Resync(CEILING)
    for mono in range(0, 400, 10):
        detector.observe(float(mono), None, make())
    out = detector.fields(390.0)
    assert "resync_ceiling_pct" not in out
    assert "resync_over_ceiling" not in out


SPREAD_SPEC = dict(SPEC, cell_spread={"device": "bms",
                                      "field": "cell_spread_volts"},
                   spread_below=0.03)


def with_spread(spread, age=20.0):
    values = readings()
    if spread is not None:
        values["bms"]["fields"]["cell_spread_volts"] = spread
        values["bms"]["age_seconds"] = age
    return values


def test_a_pack_with_balanced_cells_is_due_like_any_full_bank():
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 400, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.02))
    assert detector.fields(390.0)["resync_due"] == 1.0


def test_a_pack_whose_cells_are_far_apart_is_never_due():
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 900, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.12))
    out = detector.fields(890.0)
    assert out["resync_due"] == 0.0
    assert out["resync_full_seconds"] == 0.0
    assert out["resync_readings_fresh"] == 1.0


def test_a_spread_exactly_at_the_limit_counts_as_balanced():
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 400, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.03))
    assert detector.fields(390.0)["resync_due"] == 1.0


@pytest.mark.parametrize("spread", [None, float("nan")])
def test_a_spread_that_is_missing_or_not_a_number_is_never_full(spread):
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 900, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(spread))
    out = detector.fields(890.0)
    assert out["resync_due"] == 0.0
    assert out["resync_readings_fresh"] == 0.0


def test_a_stale_spread_alone_is_never_full():
    spec = dict(SPREAD_SPEC, cell_spread={"device": "cells",
                                          "field": "cell_spread_volts"})
    detector = resync.Resync(spec)
    for mono in range(0, 900, 10):
        values = readings()
        values["cells"] = {"fields": {"cell_spread_volts": 0.01},
                           "age_seconds": 500.0}
        detector.observe(float(mono), 1.0e9 + mono, values)
    out = detector.fields(890.0)
    assert out["resync_due"] == 0.0
    assert out["resync_readings_fresh"] == 0.0


def test_a_spread_that_leaves_its_limit_starts_the_hold_again():
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 250, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.02))
    detector.observe(250.0, 1.0e9 + 250, with_spread(0.05))
    assert detector.fields(250.0)["resync_full_seconds"] == 0.0


def test_the_hold_runs_in_full_again_after_the_spread_returns_within_limit():
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 250, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.02))
    detector.observe(250.0, 1.0e9 + 250, with_spread(0.05))
    for mono in range(260, 580, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.02))
    assert detector.fields(570.0)["resync_due"] == 1.0
    detector = resync.Resync(SPREAD_SPEC)
    for mono in range(0, 250, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.02))
    detector.observe(250.0, 1.0e9 + 250, with_spread(0.05))
    for mono in range(260, 550, 10):
        detector.observe(float(mono), 1.0e9 + mono, with_spread(0.02))
    assert detector.fields(540.0)["resync_due"] == 0.0

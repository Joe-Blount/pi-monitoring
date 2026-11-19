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

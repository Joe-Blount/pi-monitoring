"""The watch on the packs that have no meter: the share they carry of the
bank's current, and whether they have stopped carrying it."""

import pytest

from monitoring.control import pairwatch

SPEC = {"bank": {"device": "shunt", "field": "shunt_amps"},
        "pack": {"device": "bms", "field": "pack_amps"},
        "min_amps": 4.0, "quiet_below_pct": 12.0, "back_above_pct": 20.0,
        "stale_after": 300.0, "quiet_for": 1200.0, "back_for": 300.0}


def readings(bank, pack, at, age=1.0):
    return {"shunt": {"fields": {"shunt_amps": bank}, "age_seconds": age,
                      "taken_at": at},
            "bms": {"fields": {"pack_amps": pack}, "age_seconds": age,
                    "taken_at": at}}


def run(watch, bank, pack, seconds, start=0.0, every=30.0):
    out = {}
    now = start
    while now <= start + seconds:
        out = watch.step(readings(bank, pack, now), now)
        now += every
    return out, now


def test_a_pair_carrying_its_share_is_not_quiet():
    watch = pairwatch.Watch(SPEC)
    out, _ = run(watch, -5.2, -3.7, 1500)
    assert out["pair_share_pct"] == pytest.approx(28.8, abs=0.1)
    assert watch.quiet is not True
    out, _ = run(watch, -5.2, -3.7, 600, start=1600.0)
    assert out["pair_quiet"] == 0.0


def test_a_pair_carrying_nothing_is_quiet_after_the_quiet_time():
    watch = pairwatch.Watch(SPEC)
    out, _ = run(watch, -5.2, -5.4, 600)
    assert "pair_quiet" not in out
    out, _ = run(watch, -5.2, -5.4, 600, start=630.0)
    assert out["pair_quiet"] == 1.0


@pytest.mark.parametrize("start,every", [(1000.123, 10.03), (0.0, 59.7),
                                         (5.5, 31.37), (0.0, 30.0)])
def test_a_dead_pair_is_flagged_whatever_the_pass_times(start, every):
    watch = pairwatch.Watch(SPEC)
    out, _ = run(watch, -8.0, -8.25, 6 * 3600, start=start, every=every)
    assert out["pair_quiet"] == 1.0


def test_two_samples_twenty_minutes_apart_decide_nothing():
    watch = pairwatch.Watch(SPEC)
    watch.step(readings(-4.1, -9.0, 0.0), 0.0)
    watch.step(readings(-3.0, -2.0, 600.0), 600.0)
    out = watch.step(readings(-5.0, -3.2, 1200.0), 1200.0)
    assert "pair_quiet" not in out


def test_a_pair_that_carries_its_share_is_not_flagged_by_one_lagging_sample():
    watch = pairwatch.Watch(SPEC)
    watch.step(readings(-4.1, -12.0, 0.0), 0.0)
    now = 30.0
    seen = []
    while now < 1500:
        out = watch.step(readings(-5.0, -3.2, now), now)
        seen.append((now, out.get("pair_quiet")))
        now += 30.0
    assert all(flag != 1.0 for _, flag in seen)
    assert next(at for at, flag in seen if flag == 0.0) < 500


def test_a_dead_pair_stays_flagged_across_a_load_step_with_a_lagging_pack():
    watch = pairwatch.Watch(SPEC)
    # A dead pair: the bank's 4.2 A all goes through the metered pack, less a
    # quarter amp of meter offset.
    _, now = run(watch, -4.2, -3.95, 1500)
    assert watch.quiet is True
    # The bank steps to 20 A. One sample pairs it with the old pack reading.
    flags = [watch.step(readings(-20.0, -3.95, now), now).get("pair_quiet")]
    for _ in range(12):
        now += 30.0
        flags.append(watch.step(readings(-20.0, -19.75, now), now)
                     .get("pair_quiet"))
    assert flags == [1.0] * len(flags)


def test_a_stretch_with_a_long_gap_in_it_is_not_judged():
    watch = pairwatch.Watch(SPEC)
    now = 0.0
    for _ in range(5):
        watch.step(readings(-5.2, -5.4, now), now)
        now += 60.0
    now += 18 * 60.0
    out = watch.step(readings(-5.2, -5.4, now), now)
    assert "pair_quiet" not in out


def test_quiet_wins_where_both_stretches_would_decide():
    watch = pairwatch.Watch(SPEC)
    _, now = run(watch, -5.2, -5.4, 1500, every=60.0)
    out, _ = run(watch, -5.2, -3.4, 120, start=now, every=60.0)
    assert out["pair_quiet"] == 1.0


def test_time_at_a_low_bank_current_is_not_time_watched():
    watch = pairwatch.Watch(SPEC)
    run(watch, -5.2, -3.7, 300)
    watch2 = pairwatch.Watch(SPEC)
    watch2.step(readings(-5.2, -5.4, 0.0), 0.0)
    out = watch2.step(readings(-5.2, -5.4, 1250.0), 1250.0)
    assert "pair_quiet" not in out


def test_the_share_is_taken_in_the_banks_direction_while_charging():
    watch = pairwatch.Watch(SPEC)
    out, _ = run(watch, 6.0, 3.6, 600)
    assert out["pair_share_pct"] == pytest.approx(40.0, abs=0.1)


def test_a_bank_carrying_less_than_the_minimum_is_not_judged():
    watch = pairwatch.Watch(SPEC)
    out, _ = run(watch, -1.8, -2.0, 3000)
    assert out == {}


def test_quiet_holds_through_a_stretch_of_low_current():
    watch = pairwatch.Watch(SPEC)
    run(watch, -5.2, -5.4, 1500)
    assert watch.quiet is True
    out, _ = run(watch, -1.0, -1.2, 3000, start=1600.0)
    assert out["pair_quiet"] == 1.0


def test_quiet_clears_when_the_pair_carries_its_share_again_for_the_back_time():
    watch = pairwatch.Watch(SPEC)
    _, now = run(watch, -5.2, -5.4, 1500)
    assert watch.quiet is True
    out, _ = run(watch, -5.2, -3.7, 1500, start=now)
    assert out["pair_quiet"] == 0.0


def test_a_stale_reading_adds_nothing():
    watch = pairwatch.Watch(SPEC)
    out = {}
    for step in range(100):
        out = watch.step(readings(-5.2, -5.4, step * 30.0, age=900.0),
                         step * 30.0)
    assert out == {}


def test_the_same_reading_seen_on_two_passes_counts_once():
    watch = pairwatch.Watch(SPEC)
    for step in range(100):
        watch.step(readings(-5.2, -5.4, 0.0), step * 30.0)
    assert len(watch._window) <= 1


def test_nothing_is_published_before_a_decision_and_without_readings():
    watch = pairwatch.Watch(SPEC)
    assert watch.step({}, 0.0) == {}
    for bad in (float("nan"), float("inf"), True, None, "3"):
        assert watch.step(readings(bad, -5.0, 1.0), 1.0) == {}


# -- the block in the node file ----------------------------------------------

import types

from monitoring.control import spec


def _node(block):
    devices = [types.SimpleNamespace(name=n, enabled=True)
               for n in ("shunt", "bms")]
    return types.SimpleNamespace(control={"pair_watch": block}
                                 if block is not None else {},
                                 devices=devices)


GOOD = {"bank": {"device": "shunt", "field": "shunt_amps"},
        "pack": {"device": "bms", "field": "pack_amps"}}


def test_a_node_with_no_block_has_no_watch():
    assert spec.load_pair_watch(_node(None)) is None


def test_the_block_reads_with_its_defaults():
    got = spec.load_pair_watch(_node(GOOD))
    assert got["min_amps"] == 4.0
    assert (got["quiet_below_pct"], got["back_above_pct"]) == (12.0, 20.0)
    assert (got["stale_after"], got["quiet_for"], got["back_for"]) == (
        300.0, 1200.0, 300.0)


@pytest.mark.parametrize("change", [
    {"bank": {"device": "nowhere", "field": "x"}},
    {"pack": GOOD["bank"]},
    {"min_amps": 0},
    {"min_amps": True},
    {"quiet_below_pct": 30},
    {"back_above_pct": 101},
    {"quiet_for": 0},
    {"back_for": "30m"},
    {"back_for": "1m"},
    {"stale_after": "30m"},
    {"surprise": 1}])
def test_a_block_the_controller_cannot_use_is_refused(change):
    with pytest.raises(spec.SpecError):
        spec.load_pair_watch(_node(dict(GOOD, **change)))


def test_a_block_missing_a_source_is_refused():
    with pytest.raises(spec.SpecError):
        spec.load_pair_watch(_node({"bank": GOOD["bank"]}))

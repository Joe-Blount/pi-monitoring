"""The low-battery guard: zones, brief overrides, config and the loop."""

import pytest

from monitoring.control import guard, spec

SPEC = {"sources": {"pack_soc": {"device": "bms", "field": "soc"},
                    "shunt_soc": {"device": "shunt", "field": "soc"}},
        "stale_after": 180.0, "limit_below_pct": 15.0,
        "block_below_pct": 10.0, "rearm_pct": 20.0, "brief": 300.0,
        "brief_cooldown": 3600.0, "max_duration": 43200.0,
        "max_shed_duration": 604800.0}


def readings(pack=None, shunt=None, pack_age=0.0, shunt_age=0.0):
    out = {}
    if pack is not None:
        out["bms"] = {"fields": {"soc": pack}, "age_seconds": pack_age}
    if shunt is not None:
        out["shunt"] = {"fields": {"soc": shunt}, "age_seconds": shunt_age}
    return out


def zone(g, mono, **kwargs):
    asked = kwargs.pop("asked", False)
    return g.observe(mono, readings(**kwargs), asked)


def test_a_charge_above_the_limit_is_open():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=54) == guard.OPEN
    assert not g.blocked(0)


def test_a_charge_between_the_levels_is_limited_and_blocks():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=13) == guard.LIMITED
    assert g.blocked(0)


def test_a_charge_under_the_block_level_is_closed():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=8) == guard.CLOSED


def test_the_limit_holds_until_the_charge_reaches_the_rearm_level():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=14)
    assert zone(g, 1, pack=17) == guard.LIMITED
    assert zone(g, 2, pack=19.9) == guard.LIMITED
    assert zone(g, 3, pack=20) == guard.OPEN


def test_the_pack_is_trusted_over_a_shunt_that_reads_higher():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=13, shunt=92) == guard.LIMITED
    assert g.charge == 13 and g.source == "pack_soc"


def test_the_shunt_is_read_only_when_the_pack_is_not_fresh():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=54, pack_age=900, shunt=13) == guard.LIMITED
    assert g.source == "shunt_soc"
    assert zone(g, 1, shunt=60) == guard.OPEN


def test_no_fresh_reading_is_closed():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=54, pack_age=900, shunt=60,
                shunt_age=900) == guard.CLOSED
    assert g.charge is None
    assert zone(g, 1) == guard.CLOSED


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "50"])
def test_a_reading_that_is_not_a_number_is_not_a_charge(value):
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=value) == guard.CLOSED


def test_a_brief_override_opens_a_window_that_ends():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=13, asked=True)
    assert not g.blocked(0)
    assert g.brief_left(100) == 200
    zone(g, 299, pack=13, asked=True)
    assert not g.blocked(299)
    zone(g, 300, pack=13, asked=True)
    assert g.blocked(300)


def test_a_second_brief_override_waits_out_the_cooldown():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=13, asked=True)
    zone(g, 400, pack=13, asked=True)
    assert g.blocked(400)
    assert g.brief_wait(400) == 3200
    zone(g, 3600, pack=13, asked=True)
    assert not g.blocked(3600)


def test_a_window_needs_a_request():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=13)
    assert g.blocked(0)


def test_no_window_opens_when_closed_or_when_a_window_is_dropped():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=13, asked=True)
    assert not g.blocked(10)
    zone(g, 10, pack=8, asked=True)
    assert g.blocked(10)
    assert g.brief_left(10) == 0


def test_the_published_fields_name_the_zone_and_the_source():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=13, asked=True)
    fields = g.fields(100)
    assert fields["guard_zone"] == 1.0
    assert fields["guard_charge_pct"] == 13 and \
        fields["guard_charge_source"] == "pack_soc"
    assert fields["guard_brief_left_seconds"] == 200
    zone(g, 101)
    assert "guard_charge_pct" not in g.fields(101)


# -- what adds load ----------------------------------------------------------

@pytest.mark.parametrize("entry, tier, adds", [
    ({"force": "on"}, None, True),
    ({"force": "off"}, None, False),
    ({"force": "level", "level": 3, "bound": "at_least"}, 0, True),
    ({"force": "level", "level": 1, "bound": "at_most"}, 3, False),
    ({"force": "level", "level": 1}, 2, True),
    ({"force": "level", "level": 2}, 2, False),
    ({"force": "level", "level": 3, "bound": "exactly"}, 2, False),
    ({"force": "level", "level": 1}, None, False),
    ({"lockout": 1}, 2, False),
    (None, 2, False),
])
def test_what_adds_load(entry, tier, adds):
    assert guard.expands(entry, tier) is adds


# -- the node file -----------------------------------------------------------

def node(tmp_path, body):
    from tests.test_control_cli import controlled_node
    return controlled_node(tmp_path, extra_control=body)


def load(tmp_path, body):
    from monitoring import config
    from monitoring import drivers as driver_registry
    path = node(tmp_path, body)
    return spec.load_guard(config.load(
        str(path), known_drivers=driver_registry.names()))


GOOD = "  guard:\n    sources:\n      pack_soc: {device: bms, field: soc}\n"


def test_a_node_without_a_guard_has_none(tmp_path):
    assert load(tmp_path, "") is None


def test_a_guard_takes_its_defaults(tmp_path):
    got = load(tmp_path, GOOD)
    assert (got["limit_below_pct"], got["block_below_pct"],
            got["rearm_pct"]) == (15, 10, 20)
    assert got["brief"] == 300 and got["brief_cooldown"] == 3600
    assert got["max_duration"] == 43200 and got["stale_after"] == 180
    assert got["max_shed_duration"] == 7 * 86400
    assert list(got["sources"]) == ["pack_soc"]


@pytest.mark.parametrize("extra", [
    "    limit_below_pct: 10\n",
    "    rearm_pct: 15\n",
    "    block_below_pct: 16\n",
    "    rearm_pct: 101\n",
    "    brief: 0\n",
    "    max_duration: 0\n",
    "    max_shed_duration: 0\n",
    "    max_duration: 2d\n    max_shed_duration: 1d\n",
    "    colour: red\n",
])
def test_a_guard_with_wrong_settings_is_refused(tmp_path, extra):
    with pytest.raises(spec.SpecError):
        load(tmp_path, GOOD + extra)


@pytest.mark.parametrize("sources", [
    "    sources: {}\n",
    "    sources:\n      pack_soc: {device: nowhere, field: soc}\n",
    "    sources:\n      bank: {device: bms, field: soc}\n",
])
def test_a_guard_with_wrong_sources_is_refused(tmp_path, sources):
    with pytest.raises(spec.SpecError):
        load(tmp_path, "  guard:\n" + sources)


# -- edges -------------------------------------------------------------------

def test_a_charge_at_the_limit_is_limited_and_at_the_block_level_is_not_closed():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=15.0) == guard.LIMITED
    assert zone(g, 1, pack=10.0) == guard.LIMITED
    assert zone(g, 2, pack=9.9) == guard.CLOSED


@pytest.mark.parametrize("value", [255.0, -1.0, 100.5])
def test_a_charge_outside_zero_to_one_hundred_is_no_reading(value):
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=value) == guard.CLOSED
    assert not g.known


def test_a_guard_with_no_history_starts_limited():
    g = guard.Guard(SPEC)
    assert zone(g, 0, pack=17) == guard.LIMITED


def test_an_open_guard_stays_open_across_a_restart():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=60)
    again = guard.Guard(SPEC)
    again.restore(g.snapshot())
    assert zone(again, 10, pack=17) == guard.OPEN


def test_the_limit_stays_set_across_a_restart():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=14)
    again = guard.Guard(SPEC)
    again.restore(g.snapshot())
    assert zone(again, 10, pack=17) == guard.LIMITED


def test_the_last_brief_override_is_kept_across_a_restart():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=13, asked=True)
    again = guard.Guard(SPEC)
    again.restore(g.snapshot())
    assert zone(again, 400, pack=13, asked=True) == guard.LIMITED
    assert again.blocked(400)
    assert again.brief_wait(400) == 3200


def test_a_gap_in_the_readings_neither_sets_nor_lifts_the_limit():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=60)
    assert zone(g, 1) == guard.CLOSED
    assert zone(g, 2, pack=17) == guard.OPEN
    zone(g, 3, pack=14)
    zone(g, 4)
    assert zone(g, 5, pack=17) == guard.LIMITED


def test_only_a_reading_at_or_under_the_limit_is_low():
    g = guard.Guard(SPEC)
    zone(g, 0, pack=15)
    assert g.low
    zone(g, 1, pack=17)
    assert not g.low
    zone(g, 2)
    assert not g.low


@pytest.mark.parametrize("held", [None, "x", {"limited": "yes",
                                              "last_brief": float("nan"),
                                              "window_end": True}])
def test_a_damaged_snapshot_changes_nothing(held):
    g = guard.Guard(SPEC)
    g.restore(held)
    assert g.snapshot() == guard.Guard(SPEC).snapshot()


def test_a_brief_cooldown_no_longer_than_the_brief_is_refused(tmp_path):
    with pytest.raises(spec.SpecError):
        load(tmp_path, GOOD + "    brief_cooldown: 5m\n")


def test_after_a_reboot_the_brief_cooldown_counts_from_the_first_pass():
    g = guard.Guard(SPEC)
    g.assume_recent_brief()
    zone(g, 100, pack=13, asked=True)
    assert g.blocked(100)
    assert g.brief_wait(100) == 3600
    zone(g, 3700, pack=13, asked=True)
    assert not g.blocked(3700)

"""The override module: the one writer of the switches file.

The command line and the override page both change the switches file through
this module, so the two cannot disagree about what a force looks like.
"""

import datetime
import json
import os
import threading
import time
import zoneinfo

import pytest

from monitoring.control import files, override

ZONE = zoneinfo.ZoneInfo("America/Chicago")


def read(path):
    with open(path) as handle:
        return json.load(handle)


def test_a_force_is_written_with_its_state_and_expiry(tmp_path):
    path = str(tmp_path / "switches.json")
    override.force("cameras", "on", 1000.0, path=path)
    assert read(path)["loads"]["cameras"] == {
        "force": "on", "expires_epoch": 1000.0}


def test_a_force_on_of_five_minutes_or_less_is_marked_short(tmp_path):
    path = str(tmp_path / "switches.json")
    now = time.time()
    override.force("cameras", "on", now + 300.0, path=path)
    assert read(path)["loads"]["cameras"]["short"] is True


@pytest.mark.parametrize("state, length", [
    ("on", 900.0), ("on", 12 * 3600.0), ("off", 300.0)])
def test_any_other_force_is_not_marked_short(tmp_path, state, length):
    path = str(tmp_path / "switches.json")
    override.force("cameras", state, time.time() + length, path=path)
    assert "short" not in read(path)["loads"]["cameras"]


def test_a_force_keeps_the_other_loads_and_the_shedding_switch(tmp_path):
    path = str(tmp_path / "switches.json")
    files.write_switches({"shedding_enabled": False,
                          "loads": {"pump": {"force": "off",
                                             "expires_epoch": 5.0}}}, path)
    override.force("cameras", "on", 1000.0, path=path)
    record = read(path)
    assert record["shedding_enabled"] is False
    assert record["loads"]["pump"] == {"force": "off", "expires_epoch": 5.0}


def test_clear_removes_only_the_named_force(tmp_path):
    path = str(tmp_path / "switches.json")
    override.force("cameras", "on", 1000.0, path=path)
    override.force("pump", "off", 1000.0, path=path)
    override.clear("cameras", path=path)
    assert set(read(path)["loads"]) == {"pump"}


def test_set_shedding_writes_the_switch(tmp_path):
    path = str(tmp_path / "switches.json")
    override.set_shedding(False, path=path)
    assert read(path)["shedding_enabled"] is False
    override.set_shedding(True, path=path)
    assert read(path)["shedding_enabled"] is True


def test_a_state_other_than_on_or_off_is_refused(tmp_path):
    with pytest.raises(override.OverrideError):
        override.force("cameras", "sideways", 1000.0,
                       path=str(tmp_path / "s.json"))


def test_a_load_outside_the_known_set_is_refused(tmp_path):
    path = tmp_path / "switches.json"
    with pytest.raises(override.OverrideError, match="camras"):
        override.force("camras", "on", 1000.0, path=str(path),
                       known={"cameras"})
    assert not path.exists()


def test_a_force_without_a_finite_expiry_is_refused(tmp_path):
    for expires in (None, float("inf"), float("nan"), True):
        with pytest.raises(override.OverrideError):
            override.force("cameras", "on", expires,
                           path=str(tmp_path / "s.json"))


def test_expiry_for_a_duration_counts_from_the_time_given():
    assert override.expiry_for("15m", now=100.0) == 1000.0


def test_expiry_for_a_bad_duration_is_refused():
    with pytest.raises(override.OverrideError):
        override.expiry_for("soon", now=0.0)


def test_expiry_until_reads_the_time_in_the_sites_zone():
    expected = datetime.datetime(2026, 11, 8, 18, 30, tzinfo=ZONE).timestamp()
    assert override.expiry_until("2026-11-08 18:30", ZONE) == expected


def test_expiry_until_accepts_the_form_a_browser_sends():
    expected = datetime.datetime(2026, 11, 8, 18, 30, tzinfo=ZONE).timestamp()
    assert override.expiry_until("2026-11-08T18:30", ZONE) == expected


def test_expiry_until_refuses_an_unreadable_time():
    with pytest.raises(override.OverrideError):
        override.expiry_until("tomorrow", ZONE)


def test_two_writers_at_once_keep_both_changes(tmp_path):
    path = str(tmp_path / "switches.json")
    names = ["load%d" % index for index in range(20)]
    threads = [threading.Thread(target=override.force,
                                args=(name, "on", 1000.0),
                                kwargs={"path": path})
               for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(read(path)["loads"]) == set(names)


def test_the_files_stay_readable_by_others_under_a_strict_umask(tmp_path):
    import os
    import stat
    path = str(tmp_path / "switches.json")
    old = os.umask(0o077)
    try:
        override.force("cameras", "on", 1000.0, path=path)
    finally:
        os.umask(old)
    for name in (path, path + ".lock"):
        assert stat.S_IMODE(os.stat(name).st_mode) & 0o044 == 0o044


def test_the_lock_is_never_taken_through_a_link(tmp_path):
    import os
    target = tmp_path / "elsewhere"
    target.write_text("")
    os.chmod(target, 0o600)
    path = str(tmp_path / "switches.json")
    os.symlink(target, path + ".lock")
    with pytest.raises(OSError):
        override.force("cameras", "on", 1000.0, path=path)
    assert oct(os.stat(target).st_mode & 0o777) == oct(0o600)


# -- expired forces ---------------------------------------------------------

def test_an_expired_force_is_removed(tmp_path):
    path = str(tmp_path / "switches.json")
    override.force("cameras", "on", 1000.0, path=path)
    override.prune_expired(1000.0, path=path)
    assert read(path)["loads"] == {}


def test_a_force_still_running_is_kept(tmp_path):
    path = str(tmp_path / "switches.json")
    override.force("cameras", "off", 1000.0, path=path)
    override.prune_expired(999.0, path=path)
    assert read(path)["loads"]["cameras"]["force"] == "off"


def test_a_force_with_no_readable_expiry_is_removed(tmp_path):
    """The controller already treats one as expired, so it holds nothing."""
    path = str(tmp_path / "switches.json")
    files.write_switches({"loads": {"cameras": {"force": "on",
                                                "expires_epoch": "soon"}}},
                         path)
    override.prune_expired(1.0, path=path)
    assert read(path)["loads"] == {}


def test_pruning_keeps_everything_that_is_not_an_expired_force(tmp_path):
    path = str(tmp_path / "switches.json")
    files.write_switches({
        "shedding_enabled": False,
        "loads": {"cameras": {"force": "on", "expires_epoch": 5.0},
                  "nvr": {"force": "off", "expires_epoch": 50.0},
                  "irrigation.clear_lockout": {"at": 1.0}}}, path)
    override.prune_expired(10.0, path=path)
    record = read(path)
    assert record["shedding_enabled"] is False
    assert record["loads"] == {
        "nvr": {"force": "off", "expires_epoch": 50.0},
        "irrigation.clear_lockout": {"at": 1.0}}


def test_pruning_with_nothing_expired_leaves_the_file_untouched(tmp_path):
    path = str(tmp_path / "switches.json")
    override.force("cameras", "on", 1000.0, path=path)
    stamp = (tmp_path / "switches.json").stat().st_mtime_ns
    override.prune_expired(1.0, path=path)
    assert (tmp_path / "switches.json").stat().st_mtime_ns == stamp


def test_an_unreadable_switches_file_is_never_pruned(tmp_path):
    """Writing over it would replace whatever the operator set with
    nothing."""
    path = tmp_path / "switches.json"
    path.write_text("{not json")
    override.prune_expired(10.0, path=str(path))
    assert path.read_text() == "{not json"


def test_expired_names_the_forces_past_their_expiry():
    switches = {"loads": {"a": {"force": "on", "expires_epoch": 5.0},
                          "b": {"force": "off", "expires_epoch": 50.0},
                          "c": {"force": "on"},
                          "d.clear_lockout": {"at": 1.0}}}
    assert sorted(override.expired(switches, 10.0)) == ["a", "c"]


# -- holding a level ---------------------------------------------------------

LEVELS = {"cameras": {1, 2}}


def test_a_held_level_is_written_with_its_expiry(tmp_path):
    path = str(tmp_path / "switches.json")
    override.hold_level("cameras", 2, 5000.0, path=path, levels=LEVELS)
    assert files.read_switches(path)["loads"]["cameras"] == {
        "force": "level", "level": 2, "bound": "exactly",
        "expires_epoch": 5000.0}


@pytest.mark.parametrize("bound", ["at_least", "at_most"])
def test_a_held_level_carries_how_it_binds(tmp_path, bound):
    path = str(tmp_path / "switches.json")
    override.hold_level("cameras", 1, 5000.0, path=path, levels=LEVELS,
                        bound=bound, brief=True)
    assert files.read_switches(path)["loads"]["cameras"] == {
        "force": "level", "level": 1, "bound": bound, "brief": True,
        "expires_epoch": 5000.0}


def test_a_hold_with_an_unknown_bound_is_refused(tmp_path):
    with pytest.raises(override.OverrideError):
        override.hold_level("cameras", 1, 5000.0,
                            path=str(tmp_path / "s.json"), bound="about")


def test_clearing_unchanged_loads_and_all_forces(tmp_path):
    path = str(tmp_path / "switches.json")
    override.force("a", "on", 5000.0, path=path)
    override.force("b", "off", 5000.0, path=path)
    override.force("c", "on", 5000.0, path=path)
    override.clear_lockout("p", 1.0, path=path)
    seen = files.read_switches(path)["loads"]
    override.clear_if_unchanged({"a": seen["a"], "b": seen["b"]}, path=path)
    assert sorted(files.read_switches(path)["loads"]) == [
        "c", "p.clear_lockout"]
    override.clear_all(path=path)
    assert sorted(files.read_switches(path)["loads"]) == ["p.clear_lockout"]


@pytest.mark.parametrize("name, level", [
    ("cameras", 0), ("cameras", 3), ("cameras", "1"), ("nowhere", 1)])
def test_a_hold_that_no_ladder_could_read_is_refused(tmp_path, name, level):
    path = str(tmp_path / "switches.json")
    with pytest.raises(override.OverrideError):
        override.hold_level(name, level, 5000.0, path=path, levels=LEVELS)
    assert not os.path.exists(path)


@pytest.mark.parametrize("expires", [None, float("inf"), float("nan"), True])
def test_a_hold_with_no_finite_expiry_is_refused(tmp_path, expires):
    with pytest.raises(override.OverrideError):
        override.hold_level("cameras", 1, expires,
                            path=str(tmp_path / "switches.json"),
                            levels=LEVELS)


def test_an_expired_hold_is_pruned_like_any_force(tmp_path):
    path = str(tmp_path / "switches.json")
    override.hold_level("cameras", 1, 100.0, path=path, levels=LEVELS)
    override.prune_expired(200.0, path=path)
    assert files.read_switches(path)["loads"] == {}


def test_an_unreadable_file_is_left_alone_by_a_conditional_clear(tmp_path):
    path = tmp_path / "switches.json"
    path.write_text("{not json")
    assert override.clear_if_unchanged({"a": {"force": "on"}},
                                       path=str(path)) is False
    assert path.read_text() == "{not json"


def test_an_expiry_within_the_longest_is_kept_with_no_note():
    assert override.shorten(1000.0, 0.0, 3600.0, True) == (1000.0, None)


def test_an_expiry_past_the_longest_is_cut_and_the_note_gives_both_lengths():
    expires, note = override.shorten(10 * 3600.0, 0.0, 12 * 600.0, True)
    assert expires == 7200.0
    assert note == ("An override that can add load can last at most 2 hours. "
                    "You asked for 10 hours, so it was shortened to 2 hours.")


def test_the_note_names_the_kind_of_override_by_what_it_does_to_the_load():
    _, note = override.shorten(30 * 86400.0, 0.0, 7 * 86400.0, False)
    assert note == ("An override that only reduces load can last at most "
                    "7 days. You asked for 30 days, so it was shortened to "
                    "7 days.")


def test_a_node_with_no_limit_keeps_any_expiry():
    assert override.shorten(1e9, 0.0, None, True) == (1e9, None)


def test_a_length_that_is_not_whole_is_given_in_two_units():
    _, note = override.shorten(3 * 86400.0 + 5400.0, 0.0, 3600.0, True)
    assert "You asked for 3 days 1 hour," in note


def test_auto_off_is_stored_and_survives_forces_and_clearing(tmp_path):
    path = str(tmp_path / "switches.json")
    override.set_auto_off("nvr", True, path=path)
    override.force("cameras", "on", 1000.0, path=path)
    override.clear_all(path=path)
    assert read(path)["auto_off"] == {"nvr": True}
    override.set_auto_off("nvr", False, path=path)
    assert read(path)["auto_off"] == {}


def test_auto_off_is_refused_for_a_load_that_cannot_have_it(tmp_path):
    with pytest.raises(override.OverrideError):
        override.set_auto_off("pump", True, path=str(tmp_path / "s.json"),
                              known={"nvr"})

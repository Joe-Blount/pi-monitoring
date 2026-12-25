"""The control loop, with every ambient thing held still.

The loop is the only module that reads a clock, touches a file or drives a
pin, so these tests inject all three. Nothing here waits and nothing owns
hardware.
"""

import datetime
import json
import pathlib
import zoneinfo

import pytest
import yaml

from monitoring.control import clock, decide, files, loop, relay, sun
from monitoring.control.spec import SpecError

ZONE = zoneinfo.ZoneInfo("America/Chicago")
LOCATION = {"latitude": 37.0, "longitude": -97.4}

#: A boot identity the tests control. The real one comes from /proc, which
#: does not exist on every machine the suite runs on, and the loop refuses to
#: start without one.
BOOT = "test-boot-identity"


class FakeDevice:
    def __init__(self, name, enabled=True):
        self.name = name
        self.enabled = enabled
        self.driver = "open_meteo" if name == "forecast" else "other"
        self.params = {"days": 2} if name == "forecast" else {}


class FakeNode:
    def __init__(self, loads, devices=("bms", "mppt", "shunt"), meter=None,
                 resync=None, battery=None, guard=None, runway=None,
                 pair_watch=None, alerts=None):
        self.devices = [FakeDevice(name) for name in devices]
        self.control = {"loads": loads, "relay_trigger": "high"}
        self.battery = battery or {}
        if meter is not None:
            self.control["meter"] = meter
        if resync is not None:
            self.control["resync"] = resync
        if guard is not None:
            self.control["guard"] = guard
        if runway is not None:
            self.control["runway"] = runway
        if pair_watch is not None:
            self.control["pair_watch"] = pair_watch
        if alerts is not None:
            self.control["alerts"] = alerts


LADDER = {
    "source": {"device": "bms", "field": "state_of_charge_pct"},
    "stale_after": "10m",
    "release_margin_pct": 15,
    "enter_after_readings": 1,
    "restore_dwell": "10m",
    "floor": {"sources": [
        {"device": "bms", "field": "cell_min_volts",
         "shed_below": 3.15, "restore_above": 3.25}]},
    "tiers": [
        {"below_pct": 50, "schedule": {"type": "clock",
                                       "on_from": "05:00", "on_to": "22:00"}},
        {"below_pct": 10, "schedule": {"type": "never"}},
    ],
}

CAMERAS = {"type": "dc_branch", "enabled": True, "control_pin": 23,
           "polarity": "energize_to_shed", "shed_ladder": LADDER}


def reading(soc=60.0, cell=3.30, age=1.0):
    return {"bms": {"fields": {"state_of_charge_pct": soc,
                               "cell_min_volts": cell},
                    "age_seconds": age}}


def build(tmp_path, readings=None, at=None, mono=0.0, trusted=True,
          switches=None, loads=None, boot=BOOT, prune=None, meter=None,
          resync=None, battery=None, guard=None, drop=None,
          restore_shedding=None, runway=None, devices=("bms", "mppt", "shunt"),
          latch_path=None, pair_watch=None, alerts=None):
    """A loop whose world is entirely under the test's control."""
    pin = relay.Pretend(23, relay.ENERGIZE_TO_SHED, relay.HIGH)
    published = {}

    state = {"now": at or datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE),
             "mono": mono, "readings": readings if readings is not None
             else reading()}

    machine = loop.Loop(
        FakeNode(loads or {"cameras": CAMERAS}, devices=devices, meter=meter,
                 resync=resync, battery=battery, guard=guard, runway=runway,
                 pair_watch=pair_watch, alerts=alerts),
        LOCATION, ZONE,
        relays={"cameras": pin},
        now=lambda: state["now"],
        monotonic=lambda: state["mono"],
        trust=lambda high_water=None: clock.Trust(trusted, "under test"),
        readings=lambda: state["readings"],
        switches=lambda: switches or {"shedding_enabled": True, "loads": {}},
        state_path=str(tmp_path / "state.json"),
        published_path=str(tmp_path / "published.json"),
        high_water_path=str(tmp_path / "hw.json"),
        latch_path=latch_path,
        publish=lambda _path, data: published.update(data),
        boot=boot, prune=prune or (lambda _now: None), drop=drop,
        restore_shedding=restore_shedding)
    return machine, pin, published, state


# -- not acting before there is anything to act on --------------------------

def test_no_pin_is_driven_before_a_reading_informs_a_decision(tmp_path):
    """Every load's de-energized state is its fail-safe, and that is the
    state the machine is already in while the controller is not running. So
    acting ahead of information buys nothing and costs a recorder cycle on
    every start."""
    machine, pin, _, _ = build(tmp_path, readings={})
    machine.once()
    assert pin.levels == [], "a relay moved with no reading in hand"


def test_a_force_off_is_driven_with_no_reading_in_hand(tmp_path):
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "off",
                                      "expires_epoch": 4102444800.0}}}
    for trusted in (True, False):
        machine, pin, published, _ = build(
            tmp_path, readings={}, switches=switches, trusted=trusted)
        machine.once()
        assert pin.levels == [True], (
            "a stored force off was not carried out without a reading "
            "(trusted clock: %s)" % trusted)


def test_a_force_on_waits_for_a_reading_like_any_connected_load(tmp_path):
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": 4102444800.0}}}
    machine, pin, _, _ = build(tmp_path, readings={}, switches=switches)
    machine.once()
    assert pin.levels == []


def test_the_first_informed_pass_drives_the_pin_once(tmp_path):
    machine, pin, _, _ = build(tmp_path)
    machine.once()
    assert pin.levels == [False], "connected drives this polarity low"


def test_a_held_load_is_driven_again_on_every_later_pass(tmp_path):
    """Within one boot the loop's state survives a crash and the pin does
    not, because the line is released when the process dies. A restarted loop
    must put the load back where it had it rather than wait for fresh news."""
    machine, pin, _, state = build(tmp_path)
    machine.once()
    state["readings"] = {}
    state["mono"] = 100.0
    machine.once()
    assert len(pin.levels) == 2, "stopped driving when the reading went away"


# -- the decision reaching the pin ------------------------------------------

def test_a_shed_decision_drives_the_pin_high_on_this_polarity(tmp_path):
    """The level, not the intention. A test on the decision passes while the
    pin drives the other way and the cameras run all night."""
    machine, pin, _, _ = build(
        tmp_path, readings=reading(soc=5.0),
        at=datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE))
    machine.once()
    assert pin.levels == [True]


def test_the_floor_reaches_the_pin(tmp_path):
    machine, pin, published, _ = build(tmp_path,
                                       readings=reading(soc=100.0, cell=3.10))
    machine.once()
    assert pin.levels == [True]
    assert published["loads"]["cameras"]["reason_code"] == 2.0


# -- the clock --------------------------------------------------------------

def test_an_untrusted_clock_suspends_the_schedule_and_says_so(tmp_path):
    machine, pin, published, _ = build(
        tmp_path, readings=reading(soc=45.0), trusted=False,
        at=datetime.datetime(2026, 6, 21, 23, tzinfo=ZONE))
    machine.once()
    assert published["fields"]["clock_synced"] == 0.0
    assert published["loads"]["cameras"]["schedule_suspended"] == 1.0
    assert pin.levels == [False], "the cameras run, which is also fail-safe"


def test_the_high_water_mark_is_advanced_only_from_a_trusted_clock(tmp_path):
    path = str(tmp_path / "hw.json")

    machine, _, _, _ = build(tmp_path, trusted=False)
    machine.once()
    assert files.read_high_water(path) is None, (
        "an untrusted clock set the bound that is meant to catch it")

    machine, _, _, _ = build(tmp_path, trusted=True)
    machine.once()
    assert files.read_high_water(path) is not None


def test_a_card_that_cannot_be_written_does_not_stop_it_controlling(tmp_path):
    """The mark and the state are kept for the next start. Neither is worth
    leaving a relay undriven."""
    machine, pin, _, _ = build(tmp_path, readings=reading(soc=5.0))
    (tmp_path / "plain").write_text("a file, not a directory")
    unwritable = str(tmp_path / "plain" / "file.json")
    machine._high_water_path = unwritable
    machine._state_path = unwritable
    machine.once()
    machine.once()
    assert pin.levels == [True, True], "a failed write cost a shed"


# -- latches across a reboot ------------------------------------------------

def test_a_floor_latch_survives_a_reboot_while_the_cell_is_still_short(
        tmp_path):
    latches = str(tmp_path / "latches.json")
    machine, pin, _, _ = build(tmp_path, readings=reading(cell=3.10),
                               latch_path=latches)
    machine.once()
    assert pin.levels == [True], "the floor did not shed"

    # Another boot: the state in tmpfs is gone. The cell has recovered to
    # between its shed and restore bounds.
    machine, pin, _, _ = build(tmp_path, readings=reading(cell=3.20),
                               boot="another-boot", latch_path=latches)
    machine.once()
    assert pin.levels == [True], "a reboot reconnected the load onto the cell"

    machine, pin, _, _ = build(tmp_path, readings=reading(cell=3.30),
                               boot="another-boot", latch_path=latches)
    machine.once()
    assert pin.levels == [False], "a recovered cell must release the floor"


def test_a_tier_latch_survives_a_reboot_until_the_charge_clears_its_margin(
        tmp_path):
    latches = str(tmp_path / "latches.json")
    at_night = datetime.datetime(2026, 6, 21, 23, tzinfo=ZONE)
    machine, pin, _, _ = build(tmp_path, readings=reading(soc=40.0), at=at_night,
                               latch_path=latches)
    machine.once()
    assert pin.levels == [True]

    # 55 is above the tier's 50 but inside its 15 point release margin.
    machine, pin, _, _ = build(tmp_path, readings=reading(soc=55.0), at=at_night,
                               boot="another-boot", latch_path=latches)
    machine.once()
    assert pin.levels == [True], "a reboot let the tier go"

    machine, pin, _, state = build(tmp_path, readings=reading(soc=70.0),
                                   at=at_night, boot="another-boot",
                                   latch_path=latches)
    machine.once()
    state["mono"] = 600.0
    machine.once()
    assert pin.levels[-1] is False


def test_a_restored_floor_latch_is_driven_before_any_reading(tmp_path):
    latches = str(tmp_path / "latches.json")
    machine, pin, _, _ = build(tmp_path, readings=reading(cell=3.10),
                               latch_path=latches)
    machine.once()

    machine, pin, published, _ = build(tmp_path, readings={},
                                       boot="another-boot",
                                       latch_path=latches)
    machine.once()
    assert pin.levels == [True], "a restored latch left the load running"
    assert published["loads"]["cameras"]["powered"] == 0.0


def test_a_restored_floor_latch_holds_while_its_source_is_silent(tmp_path):
    latches = str(tmp_path / "latches.json")
    machine, _, _, _ = build(tmp_path, readings=reading(cell=3.10),
                             latch_path=latches)
    machine.once()

    silent = {"bms": {"fields": {"state_of_charge_pct": 80.0},
                      "age_seconds": 1.0}}
    machine, pin, _, state = build(tmp_path, readings=silent,
                                   boot="another-boot", latch_path=latches)
    for step in range(3):
        state["mono"] = step * 100.0
        machine.once()
    assert pin.levels == [True, True, True]


def test_a_restored_tier_latch_is_driven_before_any_reading(tmp_path):
    latches = str(tmp_path / "latches.json")
    at_night = datetime.datetime(2026, 6, 21, 23, tzinfo=ZONE)
    machine, _, _, _ = build(tmp_path, readings=reading(soc=40.0),
                             at=at_night, latch_path=latches)
    machine.once()

    machine, pin, _, _ = build(tmp_path, readings={}, at=at_night,
                               boot="another-boot", latch_path=latches)
    machine.once()
    assert pin.levels == [True]


def test_a_latch_for_a_step_the_ladder_no_longer_has_is_not_restored(
        tmp_path):
    latches = tmp_path / "latches.json"
    latches.write_text(json.dumps({"cameras": {
        "latched": {"0": True, "7": True}, "floor_latched": False,
        "floor_latched_by": None}}))
    machine, _, _, _ = build(tmp_path, latch_path=str(latches))
    assert machine.state["cameras"]["latched"] == {"0": True}


def test_a_latch_key_that_is_not_a_plain_step_number_is_not_restored(
        tmp_path):
    latches = tmp_path / "latches.json"
    latches.write_text(json.dumps({"cameras": {
        "latched": {"00": True, "\u00b2": True, "0": True},
        "floor_latched": False, "floor_latched_by": None}}))
    machine, _, _, _ = build(tmp_path, latch_path=str(latches))
    assert machine.state["cameras"]["latched"] == {"0": True}


def test_a_floor_latch_with_no_owner_is_not_restored(tmp_path):
    latches = tmp_path / "latches.json"
    latches.write_text(json.dumps({"cameras": {
        "latched": {}, "floor_latched": True, "floor_latched_by": None}}))
    machine, _, _, _ = build(tmp_path, latch_path=str(latches))
    assert not machine.state["cameras"].get("floor_latched")


def test_latches_are_written_only_when_they_change(tmp_path):
    latches = tmp_path / "latches.json"
    machine, _, _, state = build(tmp_path, readings=reading(cell=3.10),
                                 latch_path=str(latches))
    machine.once()
    first = latches.stat().st_mtime_ns
    state["mono"] = 100.0
    machine.once()
    assert latches.stat().st_mtime_ns == first


def test_nothing_is_written_when_no_load_is_latched(tmp_path):
    latches = tmp_path / "latches.json"
    machine, _, _, _ = build(tmp_path, latch_path=str(latches))
    machine.once()
    assert not latches.exists()


def test_a_dry_run_leaves_no_latch_file(tmp_path):
    latches = tmp_path / "latches.json"
    machine, _, _, _ = build(tmp_path, readings=reading(cell=3.10),
                             latch_path=str(latches))
    machine.once(persist=False)
    assert not latches.exists()


def test_a_damaged_latch_file_starts_the_loop_with_no_latches(tmp_path):
    latches = tmp_path / "latches.json"
    latches.write_text("{not json")
    machine, pin, _, _ = build(tmp_path, latch_path=str(latches))
    machine.once()
    assert pin.levels == [False]


def test_a_place_with_no_sunrise_suspends_the_schedule_rather_than_crashing(
        tmp_path):
    """Impossible where this runs. A schedule that cannot be placed must not
    be applied, and the loop must survive to keep the floor working."""
    machine, pin, published, _ = build(tmp_path, readings=reading(soc=45.0),
                                       at=datetime.datetime(2026, 6, 21, 23,
                                                            tzinfo=ZONE))
    machine.location = {"latitude": 85.0, "longitude": -97.4}
    machine.once()
    assert published["fields"]["clock_synced"] == 0.0
    assert "does not rise" in published["fields"]["clock_reason"]
    assert pin.levels == [False]


# -- what it publishes ------------------------------------------------------

#: The fields every load's sub-document carries, and the ones only a value
#: in hand can add. Pinned here so that a field quietly renamed, or one
#: quietly dropped, fails against this list rather than against the loop.
LOAD_FIELDS = {"powered", "level", "shed_level", "reason_code", "reason",
               "schedule_suspended", "floor_latched", "level_changes"}
LOAD_FIELDS_WITH_A_VALUE = {"decided_on"}
LOAD_FIELDS_WHILE_THE_FLOOR_HOLDS = {"floor_latched_by"}
LOOP_FIELDS = {"clock_synced", "clock_reason", "passes", "loop_monotonic"}

#: The text fields. Everything else is a float.
TEXT_FIELDS = {"clock_reason", "reason", "floor_latched_by"}

#: How the loop names the source holding a floor: the device, a dot, the
#: field. Pinned as the literal an operator would read off a dashboard.
CELL_SOURCE = "bms.cell_min_volts"


def test_each_load_is_published_under_its_own_name(tmp_path):
    """One sub-document per load, with the field names bare, so a reader
    tags each one with the load instead of parsing a prefix off every field
    and a chart repeats over loads without naming any."""
    machine, _, published, _ = build(tmp_path)
    machine.once()
    assert set(published["fields"]) == LOOP_FIELDS
    assert set(published["loads"]) == {"cameras"}
    assert set(published["loads"]["cameras"]) == (
        LOAD_FIELDS | LOAD_FIELDS_WITH_A_VALUE)


def test_decided_on_is_absent_rather_than_zero_without_a_value(tmp_path):
    """A zero would read as a battery at zero percent."""
    machine, _, published, _ = build(tmp_path, readings={})
    machine.once()
    assert set(published["loads"]["cameras"]) == LOAD_FIELDS


@pytest.mark.parametrize("readings", [reading(), reading(cell=3.10)],
                         ids=["healthy", "floored"])
def test_every_published_number_is_a_float(tmp_path, readings):
    """InfluxDB refuses a field whose type changes between writes."""
    machine, _, published, _ = build(tmp_path, readings=readings)
    machine.once()
    everything = [published["fields"]] + list(published["loads"].values())
    for fields in everything:
        for name, value in fields.items():
            assert isinstance(value, (float, str)), name
            assert isinstance(value, str) == (name in TEXT_FIELDS), name


def test_the_floor_latch_and_its_owner_are_published_while_it_holds(tmp_path):
    """The latch outlives the reading that tripped it: it holds between the
    shedding bound and the restoring bound, and only the source that tripped
    it may release it. Both are published so a dashboard can say which
    number has to recover, not just that the cameras are off."""
    machine, _, published, state = build(tmp_path, readings=reading(cell=3.10))
    machine.once()
    cameras = published["loads"]["cameras"]
    assert cameras["floor_latched"] == 1.0
    assert cameras["floor_latched_by"] == CELL_SOURCE
    assert set(cameras) == (LOAD_FIELDS | LOAD_FIELDS_WITH_A_VALUE
                            | LOAD_FIELDS_WHILE_THE_FLOOR_HOLDS)

    state["readings"] = reading(cell=3.20)
    state["mono"] = 30.0
    machine.once()
    cameras = published["loads"]["cameras"]
    assert cameras["floor_latched"] == 1.0, "between the bounds it holds"
    assert cameras["floor_latched_by"] == CELL_SOURCE

    state["readings"] = reading(cell=3.30)
    state["mono"] = 60.0
    machine.once()
    cameras = published["loads"]["cameras"]
    assert cameras["floor_latched"] == 0.0
    assert "floor_latched_by" not in cameras


def test_the_floor_owner_is_absent_rather_than_blank_when_nothing_holds_it(
        tmp_path):
    """No source holds a latch that is not latched. A blank would be a value
    that names no device, and a query would have to know to ignore it."""
    machine, _, published, _ = build(tmp_path)
    machine.once()
    cameras = published["loads"]["cameras"]
    assert cameras["floor_latched"] == 0.0
    assert "floor_latched_by" not in cameras


def test_the_published_level_is_what_went_out_not_what_was_wanted(tmp_path):
    """On this polarity they are opposites, so a field that reported the wish
    would read backwards every time."""
    machine, _, published, _ = build(tmp_path)
    machine.once()
    assert published["loads"]["cameras"]["powered"] == 1.0
    assert published["loads"]["cameras"]["level"] == 0.0


def test_the_pass_count_advances_so_a_wedged_loop_is_visible(tmp_path):
    """Every other field would sit at its last value and look healthy."""
    machine, _, published, state = build(tmp_path)
    machine.once()
    first = published["fields"]["passes"]
    state["mono"] = 30.0
    machine.once()
    assert published["fields"]["passes"] > first


def test_a_failure_to_publish_does_not_stop_it_controlling(tmp_path):
    """Publishing is how somebody finds out. Controlling is the job."""
    pin = relay.Pretend(23, relay.ENERGIZE_TO_SHED, relay.HIGH)

    def explode(_path, _data):
        raise OSError("no space")

    machine = loop.Loop(
        FakeNode({"cameras": CAMERAS}), LOCATION, ZONE,
        relays={"cameras": pin},
        now=lambda: datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE),
        monotonic=lambda: 0.0,
        trust=lambda high_water=None: clock.Trust(True, "under test"),
        readings=lambda: reading(soc=5.0),
        switches=lambda: {"shedding_enabled": True, "loads": {}},
        state_path=str(tmp_path / "s.json"),
        high_water_path=str(tmp_path / "hw.json"),
        publish=explode, boot=BOOT)
    machine.once()
    assert pin.levels == [True], "a publishing failure cost a shed"


# -- expired forces -----------------------------------------------------

EXPIRED = {"shedding_enabled": True,
           "loads": {"cameras": {"force": "on", "expires_epoch": 1.0}}}


def test_an_expired_force_is_pruned_on_a_trusted_clock(tmp_path):
    calls = []
    machine, _, _, state = build(tmp_path, switches=EXPIRED,
                                 prune=calls.append)
    machine.once()
    assert calls == [state["now"].timestamp()]


def test_nothing_is_pruned_on_an_untrusted_clock(tmp_path):
    """An expiry cannot be judged against a clock that may be wrong, and a
    force-off still binds while the clock is untrusted."""
    calls = []
    machine, _, _, _ = build(tmp_path, switches=EXPIRED, trusted=False,
                             prune=calls.append)
    machine.once()
    assert calls == []


def test_nothing_is_pruned_on_a_dry_run(tmp_path):
    calls = []
    machine, _, _, _ = build(tmp_path, switches=EXPIRED, prune=calls.append)
    machine.once(apply=False, persist=False)
    assert calls == []


def test_nothing_is_pruned_while_every_force_is_running(tmp_path):
    """The switches file is written only when there is something to take
    out of it."""
    calls = []
    running = {"shedding_enabled": True,
               "loads": {"cameras": {"force": "on",
                                     "expires_epoch": 4_000_000_000.0}}}
    machine, _, _, _ = build(tmp_path, switches=running, prune=calls.append)
    machine.once()
    assert calls == []


def test_a_failure_to_prune_does_not_stop_it_controlling(tmp_path):
    def explode(_now):
        raise OSError("read-only file system")

    machine, pin, _, _ = build(tmp_path, switches=EXPIRED, prune=explode,
                               readings=reading(soc=5.0))
    machine.once()
    assert pin.levels == [True], "a pruning failure cost a shed"


# -- counting level changes -----------------------------------------------

def level_changes(published):
    return published["loads"]["cameras"]["level_changes"]


def test_a_first_drive_that_leaves_the_pin_de_energized_is_not_a_level_change(
        tmp_path):
    """Until the first drive the pin sits at its de-energized level, which
    is where the machine left it, so driving it there again changes nothing
    about the load."""
    machine, pin, published, _ = build(tmp_path)
    machine.once()
    assert pin.levels == [False]
    assert level_changes(published) == 0.0


def test_a_first_drive_that_energizes_the_relay_is_a_level_change(tmp_path):
    """The relay was de-energized until that drive, so the load changed
    state, and on the camera branch that is a recorder power cycle. Not
    counting it would under-report by one every boot, in exactly the case
    the counter exists for."""
    machine, pin, published, _ = build(tmp_path, readings=reading(soc=5.0))
    machine.once()
    assert pin.levels == [True]
    assert level_changes(published) == 1.0


def test_each_change_of_the_driven_level_counts_and_a_hold_does_not(tmp_path):
    machine, pin, published, state = build(tmp_path)
    seen = []
    # The tier releases only once the charge has stayed clear for the
    # restore dwell, so each step is a dwell apart.
    for step, soc in enumerate((60.0, 5.0, 5.0, 60.0, 60.0, 5.0)):
        state["readings"] = reading(soc=soc)
        state["mono"] = step * 600.0
        machine.once()
        seen.append(level_changes(published))
    assert pin.levels == [False, True, True, True, False, True]
    assert seen == [0.0, 1.0, 1.0, 1.0, 2.0, 3.0]


def test_a_force_off_that_is_cleared_before_any_reading_is_two_level_changes(
        tmp_path):
    """The pin follows the force off at once, so the published state is what
    the branch is doing, and each drive is a change of level."""
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "off",
                                      "expires_epoch": 4_000_000_000.0}}}
    machine, pin, published, state = build(tmp_path, readings={},
                                           switches=switches)
    machine.once()
    assert published["loads"]["cameras"]["powered"] == 0.0
    assert pin.levels == [True]

    switches["loads"].clear()
    state["mono"] = 100.0
    machine.once()
    assert published["loads"]["cameras"]["powered"] == 1.0
    assert pin.levels == [True, False]
    assert level_changes(published) == 2.0


def test_a_dry_run_counts_no_level_change(tmp_path):
    machine, pin, published, _ = build(tmp_path, readings=reading(soc=5.0))
    machine.once(apply=False)
    assert pin.levels == []
    assert level_changes(published) == 0.0


def test_the_count_survives_a_restart_within_a_boot_and_not_a_new_boot(
        tmp_path):
    """Kept with the rest of the loop's state, in tmpfs. A restarted loop
    that left the relay de-energized finds it there and puts it back
    there, which changes nothing, and a new boot starts from nothing."""
    machine, _, published, state = build(tmp_path, readings=reading(soc=5.0))
    machine.once()
    state["readings"] = reading(soc=60.0)
    state["mono"] = 100.0
    machine.once()
    state["mono"] = 700.0
    machine.once()
    assert level_changes(published) == 2.0

    resumed, pin, published, _ = build(tmp_path, readings=reading(soc=60.0),
                                       mono=800.0)
    resumed.once()
    assert pin.levels == [False], "put back where it was"
    assert level_changes(published) == 2.0

    rebooted, pin, published, _ = build(tmp_path, readings=reading(soc=5.0),
                                        boot="the-next-boot")
    rebooted.once()
    assert pin.levels == [True]
    assert level_changes(published) == 1.0, "counted afresh from zero"


def test_a_restart_that_finds_the_relay_dropped_counts_the_drop_and_the_return(
        tmp_path):
    """The line is released when a process ends, however it ends, so a relay
    left energized drops before the next process can put it back. On the
    camera branch that is the recorder powered and then cut again: two
    changes of level, both of which happened to the load."""
    machine, _, published, _ = build(tmp_path, readings=reading(soc=5.0))
    machine.once()
    assert level_changes(published) == 1.0

    resumed, pin, published, _ = build(tmp_path, readings=reading(soc=5.0),
                                       mono=100.0)
    resumed.once()
    assert pin.levels == [True], "put back where it was"
    assert level_changes(published) == 3.0

    resumed.once()
    assert level_changes(published) == 3.0, "the drop is counted once"


class StuckRelay:
    """A relay whose line cannot be driven."""

    def apply(self, connected):
        raise relay.RelayError("cannot drive GPIO24: under test")

    def close(self):
        pass


def two_loads(tmp_path, cameras=None, recorder=None, soc=5.0, mono=0.0,
              state_path=None):
    """Cameras on GPIO23 and a recorder on GPIO24, decided in that order,
    either of whose relays may be one that cannot be driven."""
    cameras = cameras or relay.Pretend(23, relay.ENERGIZE_TO_SHED, relay.HIGH)
    recorder = recorder or relay.Pretend(24, relay.ENERGIZE_TO_SHED, relay.HIGH)
    published = {}
    machine = loop.Loop(
        FakeNode({"cameras": CAMERAS,
                  "recorder": dict(CAMERAS, control_pin=24, min_off="10m")}),
        LOCATION, ZONE,
        relays={"cameras": cameras, "recorder": recorder},
        now=lambda: datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE),
        monotonic=lambda: mono,
        trust=lambda high_water=None: clock.Trust(True, "under test"),
        readings=lambda: reading(soc=soc),
        switches=lambda: {"shedding_enabled": True, "loads": {}},
        state_path=state_path or str(tmp_path / "state.json"),
        published_path=str(tmp_path / "published.json"),
        high_water_path=str(tmp_path / "hw.json"),
        publish=lambda _path, data: published.update(data),
        boot=BOOT)
    return machine, cameras, recorder, published


def test_a_pass_ended_by_a_relay_fault_keeps_what_the_other_pins_did(
        tmp_path):
    """A pin that cannot be driven ends the process, and the supervisor
    starts another. The pins driven before it in that pass did change, and
    the process ending released them, so the next process has to know
    where they were left."""
    machine, cameras, _, _ = two_loads(tmp_path, recorder=StuckRelay())
    with pytest.raises(relay.RelayError):
        machine.once()
    assert cameras.levels == [True]

    resumed, cameras, _, published = two_loads(tmp_path, mono=100.0)
    resumed.once()
    assert cameras.levels == [True]
    assert published["loads"]["cameras"]["level_changes"] == 3.0


def test_a_load_a_relay_fault_stopped_short_of_keeps_no_command(tmp_path):
    """The recorder was commanded off and never driven. Keeping that command
    would start its minimum off time on a change that never happened, and
    hold it off after the battery had recovered."""
    machine, _, _, _ = two_loads(tmp_path, soc=60.0)
    machine.once()

    failing, _, _, _ = two_loads(tmp_path, cameras=StuckRelay(), soc=5.0,
                                 mono=100.0)
    with pytest.raises(relay.RelayError):
        failing.once()

    resumed, _, recorder, published = two_loads(tmp_path, soc=60.0,
                                                mono=200.0)
    resumed.once()
    assert recorder.levels == [False], "the recorder runs"
    assert published["loads"]["recorder"]["powered"] == 1.0


def test_a_drive_that_fails_counts_no_change_however_often_it_is_retried(
        tmp_path):
    """The relay dropped once, when the process that energized it ended.
    Each later process that fails to drive it changes nothing."""
    machine, cameras, _, _ = two_loads(tmp_path)
    machine.once()
    assert cameras.levels == [True]

    for mono in (100.0, 200.0):
        failing, _, _, _ = two_loads(tmp_path, cameras=StuckRelay(),
                                     mono=mono)
        with pytest.raises(relay.RelayError):
            failing.once()

    resumed, cameras, _, published = two_loads(tmp_path, mono=300.0)
    resumed.once()
    assert cameras.levels == [True]
    assert published["loads"]["cameras"]["level_changes"] == 3.0


def test_a_relay_fault_is_reported_even_when_the_state_cannot_be_saved(
        tmp_path, monkeypatch):
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("read-only file system")

    monkeypatch.setattr(files, "write_state", refuse)
    machine, _, _, _ = two_loads(tmp_path, recorder=StuckRelay())
    with pytest.raises(relay.RelayError):
        machine.once()
    assert len(attempts) == 1, "the state was offered for saving"


# -- state across passes ----------------------------------------------------

def test_latches_survive_between_passes(tmp_path):
    """Written out and read back, not merely held in memory, because the
    process is restarted by its supervisor and the ratchet has to survive."""
    machine, _, _, state = build(tmp_path, readings=reading(soc=45.0))
    machine.once()
    assert files.read_state(str(tmp_path / "state.json"),
                            this_boot=BOOT) != {}

    resumed, pin, _, _ = build(tmp_path, readings=reading(soc=45.0))
    assert resumed.state["cameras"]["latched"]["0"] is True


# -- refusing to start ------------------------------------------------------

def test_a_bad_control_block_refuses_to_start(tmp_path):
    """Relays stay released, which is every load's fail-safe. A controller
    that started on a block it could not read would drive pins from
    defaults nobody wrote."""
    with pytest.raises(SpecError):
        loop.Loop(FakeNode({"cameras": dict(CAMERAS, polarity="sideways")}),
                  LOCATION, ZONE, relays={}, boot=BOOT)


def test_a_loop_with_no_boot_identity_refuses_to_start(tmp_path):
    """Every stamp it keeps is monotonic, and the identity is what makes a
    stored one comparable with a current one. Without it the state file is
    discarded on every read and the tier ratchet silently stops existing."""
    with pytest.raises(loop.LoopError) as raised:
        loop.Loop(FakeNode({"cameras": CAMERAS}), LOCATION, ZONE,
                  relays={}, boot="")
    assert "ratchet" in str(raised.value)


def test_a_dry_run_touches_no_pin(tmp_path):
    machine, pin, published, _ = build(tmp_path, readings=reading(soc=5.0))
    machine.once(apply=False)
    assert pin.levels == []
    assert published["loads"]["cameras"]["powered"] == 0.0, (
        "a dry run must still say what it would have done")


# -- a CPU fan ----------------------------------------------------------------

FAN = {"type": "cpu_fan", "enabled": True, "control_pin": 24,
       "polarity": "energize_to_connect",
       "source": {"device": "host", "field": "cpu_temp_f"},
       "stale_after": "2m", "run_above_f": 165, "stop_below_f": 145}


def fan_loop(tmp_path, world, fan=FAN):
    """A loop driving one CPU fan, with time and the reading held by the
    test. A missing temperature is a host reading with no field."""
    pin = relay.Pretend(24, relay.ENERGIZE_TO_CONNECT, relay.HIGH)
    fields = lambda: ({} if world["temp"] is None
                      else {"cpu_temp_f": world["temp"]})
    machine = loop.Loop(
        FakeNode({"cpu_fan": fan}, devices=("host",)), LOCATION, ZONE,
        relays={"cpu_fan": pin},
        now=lambda: datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE),
        monotonic=lambda: world.get("mono", 0.0),
        trust=lambda high_water=None: clock.Trust(True, "under test"),
        readings=lambda: {"host": {"fields": fields(), "age_seconds": 1.0}},
        switches=lambda: {"shedding_enabled": True, "loads": {}},
        state_path=str(tmp_path / "state.json"),
        published_path=str(tmp_path / "published.json"),
        high_water_path=str(tmp_path / "hw.json"),
        publish=lambda _path, _data: None, boot=BOOT)
    return machine, pin


def test_the_cpu_fan_pin_follows_the_chip_temperature(tmp_path):
    world = {"temp": 170.0}
    machine, pin = fan_loop(tmp_path, world)
    machine.once()
    world["temp"] = 155.0
    machine.once()
    world["temp"] = 140.0
    machine.once()
    assert pin.levels == [True, True, False]


def test_a_start_before_the_first_temperature_never_energizes_a_cold_fan(
        tmp_path):
    """After a reboot the controller's first pass usually beats the host
    driver's first poll. The fan must stay off through that pass and through
    the cold readings that follow, with the timers in force."""
    world = {"temp": None, "mono": 0.0}
    machine, pin = fan_loop(tmp_path, world,
                            dict(FAN, min_run="2m", min_off="2m"))
    machine.once()
    world["temp"] = 100.0
    for mono in (30.0, 60.0, 90.0, 120.0):
        world["mono"] = mono
        machine.once()
    assert pin.levels and True not in pin.levels


# -- measuring what a load draws ---------------------------------------------

def metered(tmp_path):
    return {"shunt": {"device": "shunt", "field": "shunt_amps"},
            "charge": [{"device": "mppt", "field": "battery_amps"}],
            "state_file": str(tmp_path / "loads.json")}


def metered_reading(soc, amps, taken, mono):
    out = reading(soc=soc)
    out["shunt"] = {"fields": {"shunt_amps": amps},
                    "age_seconds": mono - taken, "taken_at": taken}
    out["mppt"] = {"fields": {"battery_amps": 0.0}, "age_seconds": 5.0,
                   "taken_at": mono - 5.0}
    return out


def shed_cameras_while_metered(tmp_path, state, machine):
    """Cameras running at noon, then shed, with a shunt reading a minute."""
    for mono, soc, amps, taken in [
            (0.0, 60.0, -6.0, 0.0), (100.0, 60.0, -6.0, 95.0),
            (110.0, 5.0, -6.0, 95.0), (240.0, 5.0, -2.0, 235.0),
            (300.0, 5.0, -2.0, 295.0), (400.0, 5.0, -2.0, 395.0)]:
        state["mono"] = mono
        state["now"] = datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE) \
            + datetime.timedelta(seconds=mono)
        state["readings"] = metered_reading(soc, amps, taken, mono)
        machine.once()


def test_a_load_the_loop_sheds_is_measured_kept_on_the_card_and_published(
        tmp_path):
    machine, pin, published, state = build(tmp_path, meter=metered(tmp_path))
    shed_cameras_while_metered(tmp_path, state, machine)
    assert pin.levels[-1] is True
    kept = json.loads((tmp_path / "loads.json").read_text())
    assert kept["cameras"]["day"]["amps"] == pytest.approx(4.0)
    cameras = published["figures"]["cameras"]
    assert cameras["draw_day_amps"] == pytest.approx(4.0)
    assert cameras["draw_day_at"] == pytest.approx(kept["cameras"]["day"]["at"])


def test_a_figure_kept_on_the_card_is_published_by_the_next_process(tmp_path):
    (tmp_path / "loads.json").write_text(json.dumps(
        {"cameras": {"night": {"amps": 2.9, "at": 1.0e9}},
         "base": {"amps": 1.8, "at": 1.0e9}}))
    machine, _, published, _ = build(tmp_path, meter=metered(tmp_path))
    machine.once()
    assert published["figures"]["cameras"]["draw_night_amps"] == 2.9
    assert published["fields"]["base_amps"] == 1.8


def test_a_load_the_node_file_disables_still_reports_what_it_draws(tmp_path):
    (tmp_path / "loads.json").write_text(json.dumps(
        {"irrigation": {"wet": {"amps": 46.4, "at": 1.0e9}}}))
    machine, _, published, _ = build(tmp_path, meter=metered(tmp_path))
    machine.once()
    assert "irrigation" not in published["loads"]
    assert published["figures"]["irrigation"] == {
        "draw_wet_amps": 46.4, "draw_wet_at": 1.0e9}


def test_a_node_with_every_load_disabled_still_reports_what_they_draw(
        tmp_path):
    (tmp_path / "loads.json").write_text(json.dumps(
        {"cameras": {"night": {"amps": 2.9, "at": 1.0e9}},
         "base": {"amps": 1.8, "at": 1.0e9}}))
    machine, _, published, _ = build(
        tmp_path, meter=metered(tmp_path),
        loads={"cameras": dict(CAMERAS, enabled=False)})
    machine.once()
    assert published["loads"] == {}
    assert published["figures"]["cameras"]["draw_night_amps"] == 2.9
    assert published["fields"]["base_amps"] == 1.8


def test_a_meter_that_cannot_write_its_card_leaves_control_alone(
        tmp_path, monkeypatch, capsys):
    write_json = loop.files.write_json

    def refuse(path, *args, **kwargs):
        if path.endswith("loads.json"):
            raise OSError("read-only file system")
        return write_json(path, *args, **kwargs)
    monkeypatch.setattr(loop.files, "write_json", refuse)
    machine, pin, published, state = build(tmp_path, meter=metered(tmp_path))
    shed_cameras_while_metered(tmp_path, state, machine)
    state["mono"] += 10.0
    machine.once()
    assert pin.levels[-1] is True
    assert published["figures"]["cameras"]["draw_day_amps"] == \
        pytest.approx(4.0)
    assert capsys.readouterr().err.count("load meter:") == 1


def test_a_meter_that_fails_leaves_control_alone(tmp_path, monkeypatch):
    machine, pin, _, state = build(tmp_path, meter=metered(tmp_path))
    def broken(*_args, **_kwargs):
        raise ValueError("broken")
    monkeypatch.setattr(machine._meter, "observe", broken)
    shed_cameras_while_metered(tmp_path, state, machine)
    assert pin.levels[-1] is True


# -- the board's trigger, from the node file to the pin ----------------------

@pytest.fixture
def mock_pins(monkeypatch):
    """gpiozero's mock factory, so a test reads the voltage on the pin, put
    where the controller takes its factory from."""
    from gpiozero.pins.mock import MockFactory
    factory = MockFactory()
    monkeypatch.setattr(relay, "controller_factory", lambda: factory)
    yield factory
    factory.reset()


@pytest.mark.parametrize("trigger,shed_voltage", [("high", True),
                                                  ("low", False)])
def test_the_node_trigger_reaches_the_pin_through_the_loop_own_relays(
        tmp_path, mock_pins, trigger, shed_voltage):
    """Nothing injected between the node file and the pin: the loop builds
    its own relays from the spec, as it does on the machine. The published
    level is whether the coil is energized, whichever voltage did it."""
    node = FakeNode({"cameras": CAMERAS})
    node.control["relay_trigger"] = trigger
    soc = {"value": 5.0}
    mono = {"value": 0.0}
    published = {}
    machine = loop.Loop(
        node, LOCATION, ZONE,
        now=lambda: datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE),
        monotonic=lambda: mono["value"],
        trust=lambda high_water=None: clock.Trust(True, "under test"),
        readings=lambda: reading(soc=soc["value"]),
        switches=lambda: {"shedding_enabled": True, "loads": {}},
        state_path=str(tmp_path / "state.json"),
        published_path=str(tmp_path / "published.json"),
        high_water_path=str(tmp_path / "hw.json"),
        publish=lambda _path, data: published.update(data),
        boot=BOOT)
    try:
        machine.once()
        assert mock_pins.pin(23).state is shed_voltage
        assert published["loads"]["cameras"]["level"] == 1.0
        assert published["loads"]["cameras"]["powered"] == 0.0

        soc["value"] = 90.0
        machine.once()
        mono["value"] = 600.0
        machine.once()
        assert mock_pins.pin(23).state is (not shed_voltage)
        assert published["loads"]["cameras"]["level"] == 0.0
        assert published["loads"]["cameras"]["powered"] == 1.0
    finally:
        machine.close()


def test_the_vent_fan_pin_follows_both_temperatures_through_its_dwells(tmp_path):
    raw = yaml.safe_load(
        (pathlib.Path(__file__).resolve().parent.parent / "sites" / "blind1"
         / "upstairs.yaml").read_text())["control"]["loads"]["vent_fan"]
    world = {"inside": 85.0, "outside": 60.0, "mono": 0.0}
    pin = relay.Pretend(26, relay.ENERGIZE_TO_CONNECT, relay.HIGH)
    machine = loop.Loop(
        FakeNode({"vent_fan": raw}, devices=("box", "outdoor_temp")),
        LOCATION, ZONE,
        relays={"vent_fan": pin},
        now=lambda: datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE),
        monotonic=lambda: world["mono"],
        trust=lambda high_water=None: clock.Trust(True, "under test"),
        readings=lambda: {
            "box": {"fields": {"temp": world["inside"]}, "age_seconds": 1.0},
            "outdoor_temp": {"fields": {"temp": world["outside"]},
                             "age_seconds": 1.0}},
        switches=lambda: {"shedding_enabled": True, "loads": {}},
        state_path=str(tmp_path / "state.json"),
        published_path=str(tmp_path / "published.json"),
        high_water_path=str(tmp_path / "hw.json"),
        publish=lambda _path, _data: None, boot=BOOT)
    machine.once()
    world["mono"] = 120.0
    machine.once()      # past the run dwell, held by the minimum off time
    world["mono"] = 300.0
    machine.once()
    world["inside"] = 70.0
    world["mono"] = 700.0
    machine.once()      # the stop dwell starts
    world["mono"] = 1000.0
    machine.once()
    assert pin.levels == [False, False, True, True, False]


def garage_heating_loop(tmp_path, world):
    """The heating block as the node file ships it, through the real loop."""
    raw = yaml.safe_load(
        (pathlib.Path(__file__).resolve().parent.parent / "sites" / "garage"
         / "garage.yaml").read_text())["control"]["loads"]["battery_heating"]
    raw = dict(raw, enabled=True)
    pin = relay.Pretend(24, relay.ENERGIZE_TO_CONNECT, relay.HIGH)

    def pack(temp):
        return {"fields": {"temp_1": temp, "temp_2": temp,
                           "state_of_charge_pct": world["soc"]},
                "age_seconds": 1.0}

    def readings():
        if world.get("nothing"):
            return {}
        out = {"pack1": pack(world["temp"]), "pack2": pack(world["temp"]),
               "inverter": {"fields": {"pv_volts": world["volts"]},
                            "age_seconds": 1.0}}
        if world.get("wm2") is not None:
            rise = sun.events(world["now"].date(), LOCATION["latitude"],
                              LOCATION["longitude"], ZONE)[0]
            out["forecast"] = {"fields": {"shortwave_wm2": world["wm2"],
                                          "sunrise_epoch": rise.timestamp()},
                               "age_seconds": 1.0}
        return out

    published = {}
    machine = loop.Loop(
        FakeNode({"battery_heating": raw},
                 devices=("pack1", "pack2", "inverter", "forecast")),
        LOCATION, ZONE,
        relays={"battery_heating": pin},
        now=lambda: world["now"],
        monotonic=lambda: world["mono"],
        trust=lambda high_water=None: clock.Trust(world.get("trusted", True),
                                                  "under test"),
        readings=readings,
        switches=lambda: {"shedding_enabled": True, "loads": {}},
        state_path=str(tmp_path / "state.json"),
        published_path=str(tmp_path / "published.json"),
        high_water_path=str(tmp_path / "hw.json"),
        publish=lambda _path, data: published.update(data), boot=BOOT)
    return machine, pin, published


def test_the_heater_pin_stays_untouched_until_a_reading_informs_a_decision(
        tmp_path):
    world = {"temp": 35.0, "volts": 100.0, "soc": 60.0, "mono": 0.0,
             "nothing": True,
             "now": datetime.datetime(2026, 12, 21, 12, tzinfo=ZONE)}
    machine, pin, _ = garage_heating_loop(tmp_path, world)
    machine.once()
    assert pin.levels == []
    world["nothing"] = False
    machine.once()
    assert pin.levels == [False]


def test_the_heater_pin_follows_the_sun_through_dwell_and_off_time(tmp_path):
    world = {"temp": 35.0, "volts": 100.0, "soc": 60.0, "mono": 0.0,
             "now": datetime.datetime(2026, 12, 21, 12, tzinfo=ZONE)}
    machine, pin, published = garage_heating_loop(tmp_path, world)
    machine.once()              # the dwell starts
    world["mono"] = 300.0
    machine.once()              # past the dwell, held by the minimum off time
    world["mono"] = 900.0
    machine.once()
    assert published["loads"]["battery_heating"]["powered"] == 1.0
    world["temp"] = 55.0
    world["mono"] = 1000.0
    machine.once()              # the stop dwell starts
    world["mono"] = 1300.0
    machine.once()
    assert pin.levels == [False, False, True, True, False]
    assert published["loads"]["battery_heating"]["reason_code"] == 8.0


def test_the_heater_preheats_before_sunrise_through_the_real_sun_times(tmp_path):
    """The loop computes sunrise from the location, so this reads the sun times
    the same way the service does rather than a table in a test."""
    world = {"temp": 35.0, "volts": 17.0, "soc": 60.0, "wm2": 300.0, "mono": 0.0,
             "now": datetime.datetime(2026, 12, 21, 6, 30, tzinfo=ZONE)}
    machine, pin, published = garage_heating_loop(tmp_path, world)
    machine.once()
    world["mono"] = 900.0
    machine.once()
    assert pin.levels == [False, True]
    assert "preheat" in published["loads"]["battery_heating"]["reason"]


def test_the_heater_does_not_preheat_through_the_loop_on_an_untrusted_clock(
        tmp_path):
    world = {"temp": 35.0, "volts": 17.0, "soc": 60.0, "wm2": 300.0, "mono": 0.0,
             "trusted": False,
             "now": datetime.datetime(2026, 12, 21, 6, 30, tzinfo=ZONE)}
    machine, pin, published = garage_heating_loop(tmp_path, world)
    machine.once()
    world["mono"] = 900.0
    machine.once()
    assert pin.levels == [False, False]
    assert "clock" in published["loads"]["battery_heating"]["reason"]


def test_the_heater_daily_count_survives_a_restart_within_a_boot(tmp_path):
    world = {"temp": 35.0, "volts": 100.0, "soc": 60.0, "mono": 0.0,
             "now": datetime.datetime(2026, 12, 21, 12, tzinfo=ZONE)}
    machine, _, _ = garage_heating_loop(tmp_path, world)
    machine.once()
    world["mono"] = 900.0
    machine.once()
    while world["mono"] < 900.0 + 5.9 * 3600:
        world["mono"] += 120.0
        machine.once()

    restarted, pin, published = garage_heating_loop(tmp_path, world)
    while world["mono"] < 900.0 + 6.1 * 3600:
        world["mono"] += 120.0
        restarted.once()
    assert pin.levels[0] is True
    assert pin.levels[-1] is False
    assert "max_run_per_day" in published["loads"]["battery_heating"]["reason"]


def test_a_controller_down_for_hours_does_not_use_up_the_heater_allowance(
        tmp_path):
    world = {"temp": 35.0, "volts": 100.0, "soc": 60.0, "mono": 0.0,
             "now": datetime.datetime(2026, 12, 21, 9, tzinfo=ZONE)}
    machine, _, _ = garage_heating_loop(tmp_path, world)
    machine.once()
    world["mono"] = 900.0
    machine.once()
    world["mono"] = 960.0
    machine.once()

    world["mono"] += 7 * 3600
    world["now"] = datetime.datetime(2026, 12, 21, 16, tzinfo=ZONE)
    restarted, pin, _ = garage_heating_loop(tmp_path, world)
    restarted.once()
    assert pin.levels == [True]


def test_a_restart_right_after_the_heat_came_on_does_not_count_the_outage(
        tmp_path):
    world = {"temp": 35.0, "volts": 100.0, "soc": 60.0, "mono": 0.0,
             "now": datetime.datetime(2026, 12, 21, 9, tzinfo=ZONE)}
    machine, first_pin, _ = garage_heating_loop(tmp_path, world)
    machine.once()
    world["mono"] = 900.0
    machine.once()
    assert first_pin.levels[-1] is True

    world["mono"] += 7 * 3600
    world["now"] = datetime.datetime(2026, 12, 21, 16, tzinfo=ZONE)
    restarted, pin, _ = garage_heating_loop(tmp_path, world)
    restarted.once()
    assert pin.levels == [True]


# -- the shunt reset detector ------------------------------------------------

def resyncing():
    return {
        "sources": {
            "shunt_soc": {"device": "shunt", "field": "state_of_charge_pct"},
            "shunt_volts": {"device": "shunt", "field": "shunt_volts"},
            "shunt_amps": {"device": "shunt", "field": "shunt_amps"},
            "pack_soc": {"device": "bms", "field": "state_of_charge_pct"},
        },
        "volts_above": 14.0, "amps_within": 1.0, "pack_soc_at_least": 100,
        "shunt_soc_below": 99, "hold": "5m", "stale_after": "3m",
    }


def full_bank(volts=14.3):
    out = reading(soc=100.0)
    out["shunt"] = {"fields": {"shunt_volts": volts, "shunt_amps": 0.3,
                               "state_of_charge_pct": 96.0},
                    "age_seconds": 10.0}
    return out


def test_a_bank_that_stays_full_is_published_as_due_a_reset(tmp_path):
    machine, pin, published, state = build(tmp_path, resync=resyncing())
    for mono in range(0, 400, 10):
        state["mono"] = float(mono)
        state["readings"] = full_bank()
        machine.once()
    assert published["fields"]["resync_due"] == 1.0
    assert published["fields"]["resync_due_at"] > 0.0


def test_a_bank_that_is_not_full_is_published_as_not_due(tmp_path):
    machine, pin, published, state = build(tmp_path, resync=resyncing())
    for mono in range(0, 400, 10):
        state["mono"] = float(mono)
        state["readings"] = full_bank(volts=13.4)
        machine.once()
    assert published["fields"]["resync_due"] == 0.0
    assert "resync_due_at" not in published["fields"]


def test_a_node_with_no_resync_publishes_no_resync_fields(tmp_path):
    machine, _, published, _ = build(tmp_path)
    machine.once()
    assert not [k for k in published["fields"] if k.startswith("resync")]


def test_a_dry_run_leaves_the_detector_unchanged(tmp_path):
    machine, _, published, state = build(tmp_path, resync=resyncing())
    for mono in range(0, 400, 10):
        state["mono"] = float(mono)
        state["readings"] = full_bank()
        machine.once(persist=False)
    state["mono"] = 400.0
    state["readings"] = full_bank()
    machine.once()
    assert published["fields"]["resync_full_seconds"] == 0.0
    assert published["fields"]["resync_due"] == 0.0


def test_a_failing_detector_is_reported_once_and_never_stops_the_loop(
        tmp_path, capsys):
    machine, pin, published, state = build(tmp_path, resync=resyncing())
    for mono in range(0, 400, 10):
        state["mono"] = float(mono)
        state["readings"] = full_bank()
        machine.once()
    assert published["fields"]["resync_due"] == 1.0

    def broken(*_):
        raise ValueError("no good")
    machine._resync.observe = broken
    driven = len(pin.levels)
    for mono in range(400, 430, 10):
        state["mono"] = float(mono)
        machine.once()
    assert len(pin.levels) == driven + 3
    assert capsys.readouterr().err.count("shunt reset check: no good") == 1
    assert not [k for k in published["fields"] if k.startswith("resync")]

    del machine._resync.observe
    state["mono"] = 430.0
    state["readings"] = full_bank()
    machine.once()
    assert published["fields"]["resync_due"] == 0.0
    assert published["fields"]["resync_full_seconds"] == 0.0


def test_a_detector_whose_fields_fail_never_stops_the_loop(tmp_path, capsys):
    machine, pin, published, state = build(tmp_path, resync=resyncing())

    def broken(_mono):
        raise ValueError("no fields")
    machine._resync.fields = broken
    driven = len(pin.levels)
    for mono in range(0, 30, 10):
        state["mono"] = float(mono)
        state["readings"] = full_bank()
        machine.once()
    assert len(pin.levels) == driven + 3
    assert "shunt reset check: no fields" in capsys.readouterr().err
    assert not [k for k in published["fields"] if k.startswith("resync")]


def test_a_reset_due_on_an_untrusted_clock_is_published_without_a_moment(
        tmp_path):
    machine, _, published, state = build(
        tmp_path, resync=resyncing(), trusted=False)
    for mono in range(0, 400, 10):
        state["mono"] = float(mono)
        state["readings"] = full_bank()
        machine.once()
    assert published["fields"]["resync_due"] == 1.0
    assert "resync_due_at" not in published["fields"]


# -- the day estimate --------------------------------------------------------

KEPT = {"cameras": {"day": {"amps": 4.0, "at": 1.0e9},
                    "night": {"amps": 6.0, "at": 1.0e9}},
        "base": {"amps": 2.0, "at": 1.0e9}}


def estimating(tmp_path, kept=KEPT, **kwargs):
    (tmp_path / "loads.json").write_text(json.dumps(kept))
    return build(tmp_path, meter=metered(tmp_path), **kwargs)


def estimate_fields(published):
    return {k: v for k, v in published["fields"].items()
            if k.startswith("est_")}


def test_a_day_estimate_is_published_from_the_figures_on_the_card(tmp_path):
    machine, _, published, _ = estimating(tmp_path)
    machine.once()
    fields = estimate_fields(published)
    assert fields["est_ah_2"] == pytest.approx(48.0)
    assert fields["est_ah_normal"] > fields["est_ah_1"] > fields["est_ah_2"]
    assert fields["est_text_2"] == "Off to save battery"
    assert fields["est_text_1"].startswith("Day only")
    assert 0.0 < fields["est_day_hours"] < 24.0


def test_no_estimate_is_published_on_a_clock_that_cannot_be_trusted(tmp_path):
    machine, _, published, _ = estimating(tmp_path, trusted=False)
    machine.once()
    assert estimate_fields(published) == {}


def test_no_estimate_is_published_before_the_figures_are_measured(tmp_path):
    machine, _, published, _ = estimating(
        tmp_path, kept={"base": {"amps": 2.0, "at": 1.0e9}})
    machine.once()
    assert estimate_fields(published) == {}


def test_a_node_with_no_meter_publishes_no_estimate(tmp_path):
    machine, _, published, _ = build(tmp_path)
    machine.once()
    assert estimate_fields(published) == {}


def test_a_day_estimate_is_worked_out_again_only_when_something_changes(
        tmp_path, monkeypatch):
    calls = []
    real = loop.estimate.day_estimate

    def counted(*args, **kwargs):
        calls.append(args[3][1]["sunrise"].date())
        return real(*args, **kwargs)
    monkeypatch.setattr(loop.estimate, "day_estimate", counted)
    machine, _, published, state = estimating(tmp_path)
    for mono in (0.0, 10.0, 20.0):
        state["mono"] = mono
        machine.once()
    assert len(calls) == 1

    machine._meter.results["base"]["amps"] = 3.0
    machine.once()
    assert len(calls) == 2
    assert published["fields"]["est_ah_2"] == pytest.approx(72.0)

    state["now"] += datetime.timedelta(days=1)
    machine.once()
    assert len(calls) == 3


def test_a_failing_estimate_is_reported_once_and_never_stops_control(
        tmp_path, monkeypatch, capsys):
    def broken(*_args, **_kwargs):
        raise ValueError("no estimate")
    monkeypatch.setattr(loop.estimate, "day_estimate", broken)
    machine, pin, published, state = estimating(tmp_path)
    driven = len(pin.levels)
    for mono in (0.0, 10.0, 20.0):
        state["mono"] = mono
        machine.once()
    assert capsys.readouterr().err.count("day estimate: no estimate") == 1
    assert estimate_fields(published) == {}
    assert len(pin.levels) == driven + 3


def test_a_dry_run_works_out_no_estimate(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(loop.estimate, "day_estimate",
                        lambda *a, **k: calls.append(1) or {})
    machine, _, _, _ = estimating(tmp_path)
    machine.once(persist=False)
    assert calls == []


def test_a_branch_wired_around_its_relay_does_not_block_the_estimate(
        tmp_path):
    (tmp_path / "loads.json").write_text(json.dumps(KEPT))
    meter_block = dict(metered(tmp_path), wired_around=["nvr"])
    machine, _, published, _ = build(
        tmp_path, meter=meter_block,
        loads={"cameras": CAMERAS, "nvr": dict(CAMERAS, control_pin=24)})
    machine.once()
    assert estimate_fields(published)["est_ah_2"] == pytest.approx(48.0)


def test_a_branch_the_node_file_turns_off_is_counted_as_running_all_day(
        tmp_path):
    kept = dict(KEPT, far={"day": {"amps": 1.0, "at": 1.0e9},
                           "night": {"amps": 1.0, "at": 1.0e9}})
    machine, _, published, _ = estimating(
        tmp_path, kept=kept,
        loads={"cameras": CAMERAS,
               "far": dict(CAMERAS, control_pin=24, enabled=False)})
    machine.once()
    assert estimate_fields(published)["est_ah_2"] == pytest.approx(48.0 + 24)


def test_a_turned_off_branch_with_no_figure_blocks_the_estimate(tmp_path):
    machine, _, published, _ = estimating(
        tmp_path,
        loads={"cameras": CAMERAS,
               "far": dict(CAMERAS, control_pin=24, enabled=False)})
    machine.once()
    assert estimate_fields(published) == {}


def test_the_estimate_appears_once_the_clock_is_trusted_on_the_same_day(
        tmp_path):
    machine, _, published, state = estimating(tmp_path, trusted=False)
    machine.once()
    assert estimate_fields(published) == {}
    machine._trust = lambda high_water=None: clock.Trust(True, "settled")
    state["mono"] = 10.0
    machine.once()
    assert "est_ah_normal" in estimate_fields(published)


def test_a_failure_after_a_good_estimate_withdraws_the_fields(
        tmp_path, monkeypatch, capsys):
    machine, _, published, state = estimating(tmp_path)
    machine.once()
    assert "est_ah_normal" in estimate_fields(published)

    def broken(*_args, **_kwargs):
        raise ValueError("gone wrong")
    monkeypatch.setattr(loop.estimate, "day_estimate", broken)
    machine._meter.results["base"]["amps"] = 3.0
    state["mono"] = 10.0
    machine.once()
    assert estimate_fields(published) == {}
    assert "day estimate: gone wrong" in capsys.readouterr().err


def test_a_failing_estimate_is_tried_again_and_reported_only_once(
        tmp_path, monkeypatch, capsys):
    attempts = []

    def broken(*_args, **_kwargs):
        attempts.append(1)
        raise ValueError("still wrong")
    monkeypatch.setattr(loop.estimate, "day_estimate", broken)
    machine, _, _, state = estimating(tmp_path)
    for mono in (0.0, 10.0, 20.0):
        state["mono"] = mono
        machine.once()
    assert len(attempts) == 3
    assert capsys.readouterr().err.count("day estimate: still wrong") == 1


def test_a_fan_the_node_file_turns_off_does_not_block_the_estimate(tmp_path):
    machine, _, published, _ = estimating(
        tmp_path,
        loads={"cameras": CAMERAS,
               "fan": {"type": "cpu_fan", "enabled": False,
                       "control_pin": 24, "polarity": "energize_to_shed"}})
    machine.once()
    assert estimate_fields(published)["est_ah_2"] == pytest.approx(48.0)


def test_a_shunt_above_what_the_bank_can_hold_is_published_as_over_the_ceiling(
        tmp_path):
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, published, state = build(
        tmp_path, resync=resyncing(), battery=packs)
    for mono in range(0, 400, 10):
        state["mono"] = float(mono)
        out = reading(soc=50.0)
        out["shunt"] = {"fields": {"shunt_volts": 13.0, "shunt_amps": -3.0,
                                   "state_of_charge_pct": 92.0},
                        "age_seconds": 10.0}
        state["readings"] = out
        machine.once()
    assert published["fields"]["resync_over_ceiling"] == 1.0
    assert published["fields"]["resync_ceiling_pct"] == pytest.approx(
        100.0 * 360.0 / 520.0)


# -- the low-battery guard ---------------------------------------------------

GUARD = {"sources": {"pack_soc": {"device": "bms",
                                  "field": "state_of_charge_pct"}}}


#: An hour after the noon the loop under test reads.
SOON = datetime.datetime(2026, 6, 21, 13, tzinfo=ZONE).timestamp()


def forced_on():
    return {"shedding_enabled": True, "loads": {"cameras": {
        "force": "on", "expires_epoch": SOON}}}


def test_a_low_battery_drops_a_force_on_and_removes_it_from_the_file(tmp_path):
    dropped = []
    machine, pin, published, _ = build(
        tmp_path, readings=reading(soc=12.0), guard=GUARD,
        switches=forced_on(), drop=dropped.extend)
    machine.once()
    assert dropped == ["cameras"]
    assert published["fields"]["guard_zone"] == 1.0
    assert published["fields"]["guard_charge_pct"] == 12.0
    assert published["loads"]["cameras"]["reason_code"] != decide.OVERRIDE


def test_a_full_battery_leaves_a_force_on_alone(tmp_path):
    dropped = []
    machine, _, published, _ = build(
        tmp_path, readings=reading(soc=80.0), guard=GUARD,
        switches=forced_on(), drop=dropped.extend)
    machine.once()
    assert dropped == []
    assert published["fields"]["guard_zone"] == 0.0
    assert published["loads"]["cameras"]["reason_code"] == decide.OVERRIDE


def test_a_brief_force_on_is_honoured_once_for_its_window(tmp_path):
    dropped = []
    brief = forced_on()
    brief["loads"]["cameras"]["brief"] = True
    machine, _, published, state = build(
        tmp_path, readings=reading(soc=12.0), guard=GUARD, switches=brief,
        drop=dropped.extend)
    machine.once()
    # A loop with no record of the last brief override counts the hour from
    # its first pass, so the first request waits.
    assert dropped == ["cameras"]
    assert published["fields"]["guard_brief_wait_seconds"] > 0
    state["mono"] = 3600.0
    machine.once()
    assert published["loads"]["cameras"]["reason_code"] == decide.OVERRIDE
    state["mono"] = 3901.0
    dropped.clear()
    machine.once()
    assert dropped == ["cameras"]


def test_a_node_with_no_guard_blocks_nothing(tmp_path):
    dropped = []
    machine, _, published, _ = build(
        tmp_path, readings=reading(soc=3.0), switches=forced_on(),
        drop=dropped.extend)
    machine.once()
    assert dropped == []
    assert "guard_zone" not in published["fields"]


def test_a_force_that_ends_when_the_bank_reads_full_is_removed_then(tmp_path):
    dropped = []
    switches = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "level", "level": 1, "bound": "at_most",
        "until_full": True, "expires_epoch": SOON}}}
    machine, _, _, state = build(tmp_path, readings=reading(soc=80.0),
                                 switches=switches, drop=dropped.extend)
    seen = {"seconds": 100.0}

    class Detector:
        spec = {"hold": 300.0}

        def observe(self, *args):
            pass

        def fields(self, _mono):
            return {"resync_full_seconds": seen["seconds"]}

    machine._resync = Detector()
    machine.once()
    machine.once()
    assert dropped == []
    seen["seconds"] = 300.0
    machine.once()
    machine.once()
    assert dropped == ["cameras"]


def test_a_gap_in_the_charge_readings_ignores_an_override_and_keeps_it(
        tmp_path):
    dropped = []
    machine, _, published, _ = build(
        tmp_path, readings={}, guard=GUARD, switches=forced_on(),
        drop=dropped.extend)
    machine.once()
    assert dropped == []
    assert published["loads"]["cameras"]["reason_code"] != decide.OVERRIDE
    assert published["fields"]["guard_zone"] == 2.0


def test_a_gap_in_the_charge_readings_keeps_a_running_force_on_as_it_was(
        tmp_path):
    dropped = []
    machine, pin, published, state = build(
        tmp_path, readings=reading(soc=80.0), guard=GUARD,
        switches=forced_on(), drop=dropped.extend)
    machine.once()
    assert published["loads"]["cameras"]["powered"] == 1.0
    state["readings"] = {}
    state["mono"] = 300.0
    machine.once()
    assert dropped == []
    assert published["fields"]["guard_zone"] == 2.0
    assert published["loads"]["cameras"]["reason_code"] == decide.OVERRIDE
    assert published["loads"]["cameras"]["powered"] == 1.0
    assert pin.levels == [False, False]


def test_switching_shedding_off_does_not_pass_the_guard(tmp_path):
    restored = []
    off = {"shedding_enabled": False, "loads": {}}
    machine, _, published, _ = build(
        tmp_path, readings=reading(soc=5.0), guard=GUARD, switches=off,
        drop=lambda seen: None, restore_shedding=lambda: restored.append(1))
    machine.once()
    assert restored == [1]
    assert published["loads"]["cameras"]["reason_code"] != (
        decide.SHEDDING_DISABLED)
    assert published["loads"]["cameras"]["powered"] == 0.0


def test_shedding_off_is_left_alone_while_the_charge_is_unknown(tmp_path):
    restored = []
    off = {"shedding_enabled": False, "loads": {}}
    machine, *_ = build(tmp_path, readings={}, guard=GUARD, switches=off,
                        restore_shedding=lambda: restored.append(1))
    machine.once()
    assert restored == []


def test_an_open_guard_stays_open_across_a_restart_of_the_loop(tmp_path):
    machine, *_ = build(tmp_path, readings=reading(soc=60.0), guard=GUARD)
    machine.once()
    machine, _, published, _ = build(tmp_path, readings=reading(soc=17.0),
                                     guard=GUARD)
    machine.once()
    assert published["fields"]["guard_zone"] == 0.0


def test_the_limit_is_kept_across_a_restart_of_the_loop(tmp_path):
    machine, *_ = build(tmp_path, readings=reading(soc=12.0), guard=GUARD)
    machine.once()
    machine, _, published, _ = build(tmp_path, readings=reading(soc=17.0),
                                     guard=GUARD)
    machine.once()
    assert published["fields"]["guard_zone"] == 1.0


def test_an_override_is_left_in_the_file_between_the_limit_and_the_rearm_level(
        tmp_path):
    dropped = []
    machine, _, published, _ = build(
        tmp_path, readings=reading(soc=17.0), guard=GUARD,
        switches=forced_on(), drop=dropped.extend)
    machine.once()
    machine.once()
    assert dropped == []
    assert published["loads"]["cameras"]["reason_code"] != decide.OVERRIDE


def test_an_expired_or_shed_override_marked_brief_asks_for_no_window(tmp_path):
    machine, *_ = build(tmp_path, guard=GUARD)
    shed = {"loads": {"a": {"force": "off", "brief": True,
                            "expires_epoch": 4e9},
                      "b": {"force": "on", "brief": True, "expires_epoch": 1},
                      "c": {"force": "level", "level": 1, "brief": True,
                            "bound": "at_most", "expires_epoch": 4e9}}}
    assert not machine._asked_brief(shed, 1e9, True)
    shed["loads"]["d"] = {"force": "on", "brief": True, "expires_epoch": 4e9}
    assert machine._asked_brief(shed, 1e9, True)


def test_the_drop_goes_through_the_file_and_keeps_a_newer_force(tmp_path):
    from monitoring.control import override
    path = str(tmp_path / "switches.json")
    override.force("cameras", "on", 4e9, path=path)
    seen = files.read_switches(path)["loads"]
    override.force("cameras", "off", 4e9, path=path)
    override.clear_if_unchanged(seen, path=path)
    assert files.read_switches(path)["loads"]["cameras"]["force"] == "off"
    override.clear_if_unchanged(files.read_switches(path)["loads"], path=path)
    assert files.read_switches(path)["loads"] == {}


def test_a_force_further_off_than_the_longest_override_is_not_read(tmp_path):
    long_force = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "on", "expires_epoch": SOON + 7 * 86400}}}
    machine, _, published, _ = build(
        tmp_path, readings=reading(soc=80.0), guard=GUARD,
        switches=long_force)
    machine.once()
    assert published["loads"]["cameras"]["reason_code"] != decide.OVERRIDE


def test_a_guard_that_blocks_sheds_a_camera_the_shedding_switch_kept_on(
        tmp_path):
    off = {"shedding_enabled": False, "loads": {}}
    loads = {"cameras": dict(CAMERAS, min_run=600, min_off=0)}
    machine, _, published, state = build(
        tmp_path, readings=reading(soc=40.0), guard=GUARD, switches=off,
        loads=loads, drop=lambda seen: None,
        restore_shedding=lambda: None)
    state["readings"] = reading(soc=60.0)
    machine.once()
    state["readings"] = reading(soc=5.0)
    state["mono"] = 10.0
    machine.once()
    assert published["loads"]["cameras"]["powered"] == 0.0


def test_an_override_too_long_is_removed_from_the_file(tmp_path):
    dropped = {}
    long_force = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "on", "expires_epoch": SOON + 7 * 86400}}}
    machine, *_ = build(tmp_path, readings=reading(soc=80.0), guard=GUARD,
                        switches=long_force, drop=dropped.update)
    machine.once()
    assert list(dropped) == ["cameras"]


def test_an_override_that_only_reduces_load_may_stand_for_days(tmp_path):
    dropped = {}
    held = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "off", "expires_epoch": SOON + 5 * 86400}}}
    machine, *_ = build(tmp_path, readings=reading(soc=80.0), guard=GUARD,
                        switches=held, drop=dropped.update)
    machine.once()
    assert dropped == {}


def test_an_override_that_only_reduces_load_is_removed_past_a_week(tmp_path):
    dropped = {}
    held = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "off", "expires_epoch": SOON + 30 * 86400}}}
    machine, *_ = build(tmp_path, readings=reading(soc=80.0), guard=GUARD,
                        switches=held, drop=dropped.update)
    machine.once()
    assert list(dropped) == ["cameras"]


class FullDetector:
    spec = {"hold": 300.0}
    seconds = 300.0

    def observe(self, *args):
        pass

    def fields(self, _mono):
        return {"resync_full_seconds": self.seconds}


def until_full(**extra):
    return {"shedding_enabled": True, "loads": {"cameras": dict({
        "force": "level", "level": 1, "bound": "at_most",
        "until_full": True, "expires_epoch": SOON}, **extra)}}


def test_a_full_bank_removal_that_failed_is_tried_again_after_the_bank_leaves_full(
        tmp_path):
    attempts = []
    state = {"fail": True}

    def drop(entries):
        attempts.append(list(entries))
        if state["fail"]:
            raise OSError("read-only")

    machine, *_ = build(tmp_path, readings=reading(soc=80.0),
                        switches=until_full(), drop=drop)
    detector = FullDetector()
    machine._resync = detector
    machine.once()
    machine.once()
    detector.seconds = 0.0
    machine.once()
    machine.once()
    state["fail"] = False
    machine.once()
    assert attempts[-1] == ["cameras"] and len(attempts) >= 3
    attempts.clear()
    machine.once()
    assert attempts == []


def test_an_until_full_override_stored_after_the_bank_was_full_is_kept(
        tmp_path):
    attempts = []
    store = {"value": {"shedding_enabled": True, "loads": {}}}
    machine, *_ = build(tmp_path, readings=reading(soc=80.0),
                        drop=lambda entries: attempts.append(list(entries)))
    machine._switches = lambda: store["value"]
    detector = FullDetector()
    machine._resync = detector
    machine.once()
    machine.once()
    detector.seconds = 0.0
    machine.once()
    machine.once()
    store["value"] = until_full()
    machine.once()
    assert attempts == []


def test_a_removal_that_could_not_read_the_file_stays_pending(tmp_path):
    results = iter([False, True])
    attempts = []

    def drop(entries):
        attempts.append(list(entries))
        return next(results)

    machine, *_ = build(tmp_path, readings=reading(soc=80.0),
                        switches=until_full(), drop=drop)
    detector = FullDetector()
    machine._resync = detector
    machine.once()
    machine.once()
    detector.seconds = 0.0
    machine.once()
    machine.once()
    assert len(attempts) == 2 and attempts[-1] == ["cameras"]


# -- lowering the shunt's count ------------------------------------------------

def clamping(tmp_path, **clamp):
    request = tmp_path / "request.json"
    block = dict(resyncing(), clamp=dict({"request_file": str(request)},
                                         **clamp))
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, published, state = build(tmp_path, resync=block,
                                         battery=packs)
    return machine, published, state, request


def feed(machine, state, start, stop, shunt_soc=92.0, pack=50.0, step=10):
    for mono in range(start, stop, step):
        state["mono"] = float(mono)
        out = reading(soc=pack)
        out["shunt"] = {"fields": {"shunt_volts": 13.0, "shunt_amps": -3.0,
                                   "state_of_charge_pct": shunt_soc},
                        "age_seconds": 10.0}
        state["readings"] = out
        machine.once()


def test_a_shunt_over_the_ceiling_for_the_hold_leaves_a_request(tmp_path):
    machine, published, state, request = clamping(tmp_path)
    feed(machine, state, 0, 290)
    assert not request.exists()
    feed(machine, state, 290, 400)
    asked = json.loads(request.read_text())
    assert asked["percent"] == 69
    assert asked["reason"] == "ceiling"
    assert asked["requested_at"] == pytest.approx(
        state["now"].timestamp(), abs=1)
    assert published["fields"]["resync_clamp_percent"] == 69.0
    assert published["fields"]["resync_clamp_requested_at"] == asked[
        "requested_at"]


def test_one_request_waits_and_another_waits_for_the_retry(tmp_path):
    machine, _, state, request = clamping(tmp_path, retry="1h")
    feed(machine, state, 0, 400)
    assert request.exists()
    request.unlink()
    feed(machine, state, 400, 3800)
    assert not request.exists()
    feed(machine, state, 3800, 4000)
    assert request.exists()
    request.unlink()
    feed(machine, state, 4000, 4300)
    assert not request.exists()


def test_a_shunt_under_the_ceiling_leaves_no_request(tmp_path):
    machine, published, state, request = clamping(tmp_path)
    feed(machine, state, 0, 600, shunt_soc=70.0)
    assert not request.exists()
    assert "resync_clamp_percent" not in published["fields"]


def test_no_request_is_left_without_a_trusted_clock(tmp_path):
    request = tmp_path / "request.json"
    block = dict(resyncing(), clamp={"request_file": str(request)})
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, _, state = build(tmp_path, resync=block, battery=packs,
                                 trusted=False)
    feed(machine, state, 0, 600)
    assert not request.exists()


def test_a_node_with_no_clamp_leaves_no_request(tmp_path):
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, published, state = build(
        tmp_path, resync=resyncing(), battery=packs)
    feed(machine, state, 0, 600)
    assert not any(tmp_path.glob("request*.json"))
    assert "resync_clamp_percent" not in published["fields"]


def test_a_request_that_cannot_be_written_does_not_stop_control(
        tmp_path, capsys):
    request = tmp_path / "missing" / "deeper" / "request.json"
    block = dict(resyncing(), clamp={"request_file": str(request)})
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, published, state = build(tmp_path, resync=block,
                                         battery=packs)
    (tmp_path / "missing").write_text("a file, not a directory")
    feed(machine, state, 0, 500)
    assert published["loads"]["cameras"]["powered"] in (0.0, 1.0)
    assert "shunt count request" in capsys.readouterr().err


def test_a_request_is_withdrawn_when_the_shunt_no_longer_reads_above_the_ceiling(
        tmp_path):
    machine, _, state, request = clamping(tmp_path)
    feed(machine, state, 0, 400)
    assert request.exists()
    feed(machine, state, 400, 500, shunt_soc=60.0)
    assert not request.exists()


def test_a_request_that_cannot_be_left_does_not_blank_the_reset_check(
        tmp_path, capsys):
    request = tmp_path / "gone" / "request.json"
    block = dict(resyncing(), clamp={"request_file": str(request)})
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, published, state = build(tmp_path, resync=block,
                                         battery=packs)
    (tmp_path / "gone").write_text("a file, not a directory")
    feed(machine, state, 0, 500)
    assert published["fields"]["resync_over_ceiling"] == 1.0
    assert capsys.readouterr().err.count("shunt count request") == 1


def test_a_request_that_is_waiting_is_not_left_again(tmp_path):
    machine, _, state, request = clamping(tmp_path, retry="1m")
    feed(machine, state, 0, 400)
    request.write_text("waiting")
    feed(machine, state, 400, 1000)
    assert request.read_text() == "waiting"


# -- setting the shunt's count to full ---------------------------------------

def syncing(tmp_path, clamp=False, **sync):
    request = tmp_path / "request.json"
    block = dict(resyncing(), sync=dict({"request_file": str(request)},
                                        **sync))
    if clamp:
        block["clamp"] = {"request_file": str(request)}
    packs = {"packs": [
        {"name": "chins", "capacity_ah": 320, "monitored": True},
        {"name": "other", "capacity_ah": 200, "monitored": False}]}
    machine, _, published, state = build(tmp_path, resync=block,
                                         battery=packs)
    return machine, published, state, request


def feed_full(machine, state, start, stop, shunt_soc=92.0, volts=14.5,
              step=10):
    for mono in range(start, stop, step):
        state["mono"] = float(mono)
        out = reading(soc=100.0)
        out["shunt"] = {"fields": {"shunt_volts": volts, "shunt_amps": 0.3,
                                   "state_of_charge_pct": shunt_soc},
                        "age_seconds": 10.0}
        state["readings"] = out
        machine.once()


def test_a_bank_that_has_read_full_for_the_hold_leaves_a_sync_request(
        tmp_path):
    machine, published, state, request = syncing(tmp_path)
    feed_full(machine, state, 0, 290)
    assert not request.exists()
    feed_full(machine, state, 290, 400)
    asked = json.loads(request.read_text())
    assert asked["percent"] == 100
    assert asked["reason"] == "sync"
    assert published["fields"]["resync_clamp_percent"] == 100.0


def test_a_sync_is_withdrawn_when_the_bank_stops_reading_full(tmp_path):
    machine, _, state, request = syncing(tmp_path)
    feed_full(machine, state, 0, 400)
    assert request.exists()
    feed_full(machine, state, 400, 420, volts=13.0)
    assert not request.exists()


def test_a_shunt_that_already_reads_full_leaves_no_sync_request(tmp_path):
    machine, _, state, request = syncing(tmp_path)
    feed_full(machine, state, 0, 600, shunt_soc=100.0)
    assert not request.exists()


def test_a_sync_waits_for_the_retry_after_the_request_is_taken(tmp_path):
    machine, _, state, request = syncing(tmp_path, retry="1h")
    feed_full(machine, state, 0, 400)
    request.unlink()
    feed_full(machine, state, 400, 3800)
    assert not request.exists()
    feed_full(machine, state, 3800, 4000)
    assert request.exists()


def test_a_sync_takes_the_place_of_a_waiting_clamp_request(tmp_path):
    machine, _, state, request = syncing(tmp_path, clamp=True)
    feed(machine, state, 0, 400)
    assert json.loads(request.read_text())["reason"] == "ceiling"
    feed_full(machine, state, 400, 800)
    assert json.loads(request.read_text())["reason"] == "sync"


def test_a_request_left_before_a_restart_is_replaced_not_trusted(tmp_path):
    machine, _, state, request = syncing(tmp_path)
    request.write_text(json.dumps({"percent": 100, "reason": "sync",
                                   "requested_at": 1.0}))
    feed_full(machine, state, 0, 400)
    assert json.loads(request.read_text())["requested_at"] > 1.0


def test_a_sync_retry_is_not_shortened_by_a_clamp_request_in_between(
        tmp_path):
    machine, _, state, request = syncing(tmp_path, clamp=True, retry="1h")
    feed_full(machine, state, 0, 400)
    assert json.loads(request.read_text())["reason"] == "sync"
    request.unlink()
    feed(machine, state, 400, 800)
    assert json.loads(request.read_text())["reason"] == "ceiling"
    request.unlink()
    feed_full(machine, state, 800, 1400)
    assert not request.exists()


# -- the look-ahead over the days of sun --------------------------------------

RUNWAY = {"forecast": {"device": "forecast"},
          "sources": {"pack_soc": {"device": "bms",
                                   "field": "state_of_charge_pct"}},
          "panel_wh_per_wh_m2": 1.0, "volts": 10.0}

MIDNIGHT = datetime.datetime(2026, 6, 21, tzinfo=ZONE).timestamp()


def runway_readings(soc=80.0, today=MIDNIGHT, age=60.0, wh=500.0):
    out = reading(soc=soc)
    out["forecast"] = {"fields": {
        "left_today_wh_m2": wh, "today_wh_m2": wh, "day1_wh_m2": wh,
        "day2_wh_m2": wh,
        "today_epoch": today}, "age_seconds": age}
    return out


def runway_loop(tmp_path, readings):
    machine, _, published, state = build(
        tmp_path, readings=readings, battery={"bank_capacity_ah": 100},
        runway=RUNWAY, devices=("bms", "mppt", "shunt", "forecast"))
    machine._estimate_fields = {"est_ah_normal": 48.0, "est_ah_1": 24.0,
                                "est_text_1": "Day only"}
    return machine, published


def test_the_runway_is_published_from_the_forecast_and_the_charge(tmp_path):
    machine, published = runway_loop(tmp_path, runway_readings())
    machine.once()
    fields = published["fields"]
    assert fields["runway_ok"] == 1.0
    assert fields["runway_charge_pct"] == 80.0
    assert "runway_low_pct_normal" in fields and "runway_pick" in fields


def test_a_stale_forecast_publishes_no_plan(tmp_path):
    machine, published = runway_loop(tmp_path, runway_readings(age=4 * 3600.0))
    machine.once()
    assert published["fields"]["runway_ok"] == 0.0
    assert "runway_pick" not in published["fields"]


def test_a_forecast_about_another_day_publishes_no_plan(tmp_path):
    machine, published = runway_loop(
        tmp_path, runway_readings(today=MIDNIGHT - 86400.0))
    machine.once()
    assert published["fields"]["runway_ok"] == 0.0


def test_no_fresh_charge_publishes_no_plan(tmp_path):
    readings = runway_readings()
    readings["bms"]["age_seconds"] = 3600.0
    machine, published = runway_loop(tmp_path, readings)
    machine.once()
    assert published["fields"]["runway_ok"] == 0.0


def test_a_node_without_a_runway_block_publishes_nothing_of_it(tmp_path):
    machine, _, published, _ = build(tmp_path)
    machine.once()
    assert not [key for key in published["fields"]
                if key.startswith("runway")]


def test_the_runway_never_changes_what_a_load_does(tmp_path):
    plain, pin, _, _ = build(tmp_path / "plain", readings=reading(soc=5.0))
    plain.once()
    watched, pin_two, _, _ = build(
        tmp_path / "watched", readings=runway_readings(soc=5.0),
        battery={"bank_capacity_ah": 100}, runway=RUNWAY,
        devices=("bms", "mppt", "shunt", "forecast"))
    watched.once()
    assert pin_two.levels == pin.levels


# -- the watch on the packs that have no meter --------------------------------

PAIR_WATCH = {"bank": {"device": "shunt", "field": "shunt_amps"},
              "pack": {"device": "bms", "field": "pack_amps"},
              "quiet_for": "20m", "back_for": "5m"}


def pair_readings(bank, pack, at):
    out = reading()
    out["bms"]["fields"]["pack_amps"] = pack
    out["bms"]["taken_at"] = at
    out["shunt"] = {"fields": {"shunt_amps": bank}, "age_seconds": 1.0,
                    "taken_at": at}
    return out


def pair_fields(published):
    return {k: v for k, v in published["fields"].items()
            if k.startswith("pair_")}


def test_a_pair_that_carries_nothing_is_published_as_quiet(tmp_path):
    machine, _, published, state = build(tmp_path, pair_watch=PAIR_WATCH)
    for step in range(80):
        state["mono"] = step * 30.0
        state["readings"] = pair_readings(-5.2, -5.4, state["mono"])
        machine.once()
    fields = pair_fields(published)
    assert fields["pair_quiet"] == 1.0
    assert fields["pair_share_pct"] < 5.0


def test_a_pair_that_carries_its_share_is_published_as_not_quiet(tmp_path):
    machine, _, published, state = build(tmp_path, pair_watch=PAIR_WATCH)
    for step in range(80):
        state["mono"] = step * 30.0
        state["readings"] = pair_readings(-5.2, -3.6, state["mono"])
        machine.once()
    assert pair_fields(published)["pair_quiet"] == 0.0


def test_a_node_with_no_pair_watch_publishes_nothing_about_a_pair(tmp_path):
    machine, _, published, _ = build(tmp_path)
    machine.once()
    assert pair_fields(published) == {}


def test_a_failing_pair_watch_does_not_stop_the_controller(tmp_path):
    machine, pin, published, state = build(tmp_path, pair_watch=PAIR_WATCH)

    def broken(*_):
        raise RuntimeError("boom")
    machine._pair.step = broken
    machine.once()
    assert pair_fields(published) == {}
    assert pin.levels != [] or published["fields"]


# -- phone alerts ----------------------------------------------------------

def alert_block(tmp_path):
    (tmp_path / "topic").write_text("a_topic\n")
    return {"label": "Blind", "flags": ["pair_quiet"],
            "topic_file": str(tmp_path / "topic"),
            "state_file": str(tmp_path / "alerts.json")}


def test_a_flag_the_loop_publishes_reaches_the_alerts(tmp_path):
    machine, _, _, state = build(tmp_path, pair_watch=PAIR_WATCH,
                                 alerts=alert_block(tmp_path))
    sent = []
    machine._alerts._send = lambda *args: sent.append(args) or True
    machine._alerts._spawn = lambda work: work()
    for step in range(80):
        state["mono"] = step * 30.0
        state["readings"] = pair_readings(-5.2, -5.4, state["mono"])
        machine.once()
    assert len(sent) == 1
    assert sent[0][1] == "a_topic"


def test_a_node_with_no_alerts_block_sends_nothing(tmp_path):
    machine, _, _, _ = build(tmp_path, pair_watch=PAIR_WATCH)
    assert machine._alerts is None


def test_failing_alerts_do_not_stop_the_controller(tmp_path):
    machine, pin, published, state = build(tmp_path, pair_watch=PAIR_WATCH,
                                           alerts=alert_block(tmp_path))

    def broken(*_):
        raise RuntimeError("boom")
    machine._alerts.step = broken
    machine.once()
    assert published["fields"]

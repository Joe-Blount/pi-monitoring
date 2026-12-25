"""The absorption time manager wired into the controller: the node file's
block, one pass of the loop, the state kept across a restart, the request
ids, the off switch, and what is published."""

import copy
import datetime
import json
import os
import pathlib
import threading

import pytest

from monitoring import config, drivers
from monitoring.control import (absorption, balance, clock, files, loop,
                                override, page, relay, spec)
from monitoring.control.absorption import LONG, SHORT
from monitoring.control.spec import SpecError
from monitoring.drivers import vedirect
from tests.test_control_cli import (BALANCE_BLOCK, LADDER, NODE_HEADER,
                                    location_file, run_control)
from tests.test_control_loop import BOOT, CAMERAS, LOCATION, ZONE
from tests.test_control_page import request, served  # noqa: F401

REPO = pathlib.Path(__file__).resolve().parent.parent
DOWNSTAIRS = str(REPO / "sites" / "blind1" / "downstairs.yaml")

HOUR = 3600.0
DAY = 86400.0
NOON = datetime.datetime(2026, 6, 21, 12, tzinfo=ZONE)

SOC = {"device": "bms", "field": "state_of_charge_pct"}

BALANCE = {"sources": {
    "cell_max": {"device": "bms", "field": "cell_max_volts"},
    "cell_spread": {"device": "bms", "field": "cell_spread_volts"}}}


@pytest.fixture(autouse=True)
def machine_clock_far_ahead(monkeypatch):
    """The loops here run on a clock of their own, days past its start.
    The request writer refuses a stamp later than the machine's monotonic
    clock, so that clock reads far ahead of every loop's, however long the
    machine running the tests has been up."""
    monkeypatch.setattr(files, "monotonic", lambda: 1e8)


class Device:
    def __init__(self, name, driver="other", params=None, enabled=True,
                 mode="poll"):
        self.name = name
        self.driver = driver
        self.params = dict(params or {})
        self.enabled = enabled
        self.mode = mode


def paths(tmp_path):
    return {"request_file": str(tmp_path / "absorption-request.json"),
            "record_file": str(tmp_path / "absorption-write.json"),
            "switch_file": str(tmp_path / "absorption-switch.json"),
            "state_file": str(tmp_path / "absorption-state.json")}


def block(tmp_path, **changes):
    where = paths(tmp_path)
    out = {"source": dict(SOC), "charger": "mppt",
           "request_file": where["request_file"],
           "switch_file": where["switch_file"],
           "state_file": where["state_file"]}
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


class Node:
    """A node with one camera ladder on the pack's state of charge, the
    pack, and the charger with its write channel."""

    def __init__(self, tmp_path, absorbing=True, balancing=True, loads=None,
                 charger=None, pushing=False):
        where = paths(tmp_path)
        self.devices = [Device("bms"), charger or Device(
            "mppt", "vedirect", {"port": "/dev/null",
                                 "request_file": where["request_file"],
                                 "record_file": where["record_file"]},
            mode="resident")]
        self.control = {"loads": copy.deepcopy(loads or {"cameras": CAMERAS}),
                        "relay_trigger": "high"}
        if balancing:
            self.control["balance"] = copy.deepcopy(BALANCE)
            if pushing:
                self.control["balance"]["push"] = {
                    "limit": {"cameras": "off"}}
        if absorbing is True:
            self.control["absorption"] = block(tmp_path)
        elif absorbing:
            self.control["absorption"] = absorbing
        self.battery = {}


def load_block(node):
    return spec.load_absorption(node, spec.load_control(node))


# -- the node file's block -----------------------------------------------------

def test_a_node_with_no_absorption_block_has_no_manager(tmp_path):
    assert load_block(Node(tmp_path, absorbing=False)) is None


def test_the_block_takes_the_files_and_the_agreed_figures(tmp_path):
    parsed = load_block(Node(tmp_path))
    where = paths(tmp_path)
    assert parsed["source"] == SOC
    assert parsed["stale_after"] == 600.0
    assert parsed["charger"] == "mppt"
    assert {key: parsed[key] for key in where} == where
    assert parsed["settings"] == absorption.resolve_settings()
    assert (parsed["settings"]["long_hours"],
            parsed["settings"]["short_hours"]) == (8.0, 2.0)


def test_the_files_default_to_the_card(tmp_path):
    node = Node(tmp_path, absorbing=block(
        tmp_path, request_file=None, switch_file=None, state_file=None))
    node.devices[1].params["request_file"] = absorption.REQUEST_FILE
    parsed = load_block(node)
    assert parsed["request_file"] == (
        "/var/lib/monitoring/absorption-request.json")
    assert parsed["switch_file"] == "/var/lib/monitoring/absorption-switch.json"
    assert parsed["state_file"] == "/var/lib/monitoring/absorption-state.json"


def test_the_hours_and_the_band_can_be_set(tmp_path):
    parsed = load_block(Node(tmp_path, absorbing=block(
        tmp_path, long_hours=9, short_hours=1.5, long_below_pct=90,
        short_at_pct=99, stale_after="5m")))
    assert parsed["settings"] == dict(absorption.DEFAULTS, long_hours=9.0,
                                      short_hours=1.5, long_below_pct=90.0,
                                      short_at_pct=99.0)
    assert parsed["stale_after"] == 300.0


@pytest.mark.parametrize("changes, words", [
    ({"extra": 1}, "extra"),
    ({"source": None}, "needs source"),
    ({"charger": None}, "needs charger"),
    ({"source": {"device": "bms", "field": "bms_state_of_charge_pct"}},
     "no shed ladder does"),
    ({"source": {"device": "ghost", "field": "state_of_charge_pct"}},
     "ghost"),
    ({"charger": "bms"}, "vedirect"),
    ({"charger": "ghost"}, "ghost"),
    ({"request_file": "/elsewhere/request.json"}, "never carried out"),
    ({"switch_file": "absorption-switch.json"}, "absolute path"),
    ({"state_file": 5}, "absolute path"),
    ({"stale_after": "0s"}, "stale_after"),
    ({"long_hours": 12}, "long_hours"),
    ({"short_hours": 9}, "short_hours"),
    ({"long_below_pct": 99}, "long_below_pct"),
    ({"long_hours": "8"}, "long_hours"),
    ({"min_change_seconds": 60}, "min_change_seconds"),
    ({"float_voltage": 13.5}, "float_voltage"),
])
def test_a_block_that_cannot_be_read_is_refused(tmp_path, changes, words):
    with pytest.raises(SpecError) as raised:
        load_block(Node(tmp_path, absorbing=block(tmp_path, **changes)))
    assert words in str(raised.value)


def test_two_names_for_one_file_are_refused(tmp_path):
    where = paths(tmp_path)
    with pytest.raises(SpecError, match="four different files"):
        load_block(Node(tmp_path, absorbing=block(
            tmp_path, state_file=where["switch_file"])))


def spelled_again(path, how):
    """`path` with one more separator, or with a "." component, before its
    last part."""
    head, tail = os.path.split(path)
    return head + ("//" if how == "//" else "/./") + tail


@pytest.mark.parametrize("how", ["//", "/./"])
@pytest.mark.parametrize("key, same_as", [
    ("state_file", "switch_file"), ("switch_file", "request_file"),
    ("state_file", "record_file")])
def test_one_file_spelled_two_ways_is_refused(tmp_path, how, key, same_as):
    where = paths(tmp_path)
    with pytest.raises(SpecError, match="four different files"):
        load_block(Node(tmp_path, absorbing=block(
            tmp_path, **{key: spelled_again(where[same_as], how)})))


@pytest.mark.parametrize("how", ["//", "/./", ""])
@pytest.mark.parametrize("key", ["switch_file", "state_file"])
@pytest.mark.parametrize("taken", [files.SWITCHES, files.BALANCE])
def test_a_file_the_controller_keeps_for_another_purpose_is_refused(
        tmp_path, how, key, taken):
    named = spelled_again(taken, how) if how else taken
    with pytest.raises(SpecError, match="none of them the overrides file"):
        load_block(Node(tmp_path, absorbing=block(tmp_path, **{key: named})))


@pytest.mark.parametrize("how", ["//", "/./"])
def test_the_request_file_may_be_spelled_another_way_on_the_device(
        tmp_path, how):
    node = Node(tmp_path)
    node.devices[1].params["request_file"] = spelled_again(
        paths(tmp_path)["request_file"], how)
    assert load_block(node)["request_file"] == paths(tmp_path)["request_file"]


def test_a_polled_charger_is_refused(tmp_path):
    """A polled vedirect read carries out no request, so a block naming
    one would ask for times that are never written."""
    node = Node(tmp_path)
    node.devices[1].mode = "poll"
    with pytest.raises(SpecError, match="resident mode"):
        load_block(node)


def test_a_charger_with_no_record_file_is_refused(tmp_path):
    node = Node(tmp_path)
    node.devices[1].params.pop("record_file")
    with pytest.raises(SpecError, match="record_file"):
        load_block(node)


def test_a_disabled_charger_is_refused(tmp_path):
    node = Node(tmp_path)
    node.devices[1].enabled = False
    with pytest.raises(SpecError, match="disabled"):
        load_block(node)


def test_a_block_with_no_balance_block_is_refused(tmp_path):
    with pytest.raises(SpecError, match="balance block"):
        load_block(Node(tmp_path, balancing=False))


def test_the_control_block_takes_the_absorption_key():
    spec.check_control_keys({"absorption": {}})


def test_the_downstairs_block_reads_as_agreed():
    node = config.load(DOWNSTAIRS, known_drivers=drivers.names())
    loads = spec.load_control(node)
    parsed = spec.load_absorption(node, loads)
    assert parsed["settings"] == dict(
        absorption.DEFAULTS, long_hours=8.0, short_hours=2.0,
        long_below_pct=95.0, short_at_pct=98.0)
    # The state of charge and its stale limit are the ones every ladder
    # reads, so the manager never acts on another figure.
    ladders = {(load["shed_ladder"]["source"]["device"],
                load["shed_ladder"]["source"]["field"],
                load["shed_ladder"]["stale_after"])
               for load in loads.values() if load.get("shed_ladder")}
    assert ladders == {(parsed["source"]["device"],
                        parsed["source"]["field"], parsed["stale_after"])}
    charger = node.find(parsed["charger"])
    assert charger.driver == "vedirect"
    assert charger.params["request_file"] == parsed["request_file"]
    assert charger.params["record_file"] == parsed["record_file"]
    assert parsed["request_file"] == absorption.REQUEST_FILE
    assert parsed["switch_file"] == absorption.SWITCH_FILE
    assert parsed["state_file"] == absorption.STATE_FILE


def test_the_charger_publishes_the_fields_the_manager_reads():
    from tests.test_node_files import known_driver_fields
    published = set(known_driver_fields()["vedirect"])
    assert {"cfg_absorption_time_h", "cfg_battery_type", "cfg_write_id",
            "cfg_write_result"} <= published


# -- the loop ------------------------------------------------------------------

class World:
    """A loop's clocks, readings and files, under the test's control. The
    pack reads `soc`, and the charger holds `charger_hours` on a battery
    type of `battery`."""

    def __init__(self, tmp_path, trusted=True, soc=60.0, charger_hours=8.0,
                 battery=255.0, last_balance=None, boot=BOOT, node=None):
        self.tmp = tmp_path
        self.now = NOON
        self.mono = 1000.0
        self.trusted = trusted
        self.soc = soc
        self.soc_age = 1.0
        self.charger = {"cfg_absorption_time_h": charger_hours,
                        "cfg_battery_type": battery}
        self.charger_age = 1.0
        self.published = {}
        self.boot = boot
        self.node = node
        self.files = paths(tmp_path)
        self.record = str(tmp_path / "top-balance.json")
        if last_balance is not None:
            files.write_balance(NOON.timestamp() - last_balance, self.record)

    def readings(self):
        out = {"bms": {"fields": {"state_of_charge_pct": self.soc,
                                  "cell_min_volts": 3.30,
                                  "cell_max_volts": 3.40,
                                  "cell_spread_volts": 0.005},
                       "age_seconds": self.soc_age, "taken_at": self.mono}}
        if self.charger is not None:
            out["mppt"] = {"fields": dict(self.charger),
                           "age_seconds": self.charger_age,
                           "taken_at": self.mono}
        if self.soc is None:
            del out["bms"]["fields"]["state_of_charge_pct"]
        return out

    def machine(self):
        switches = str(self.tmp / "switches.json")

        def publish(_path, document):
            self.published.clear()
            self.published.update(document)
        return loop.Loop(
            self.node or Node(self.tmp), LOCATION, ZONE,
            relays={"cameras": relay.Pretend(23, relay.ENERGIZE_TO_SHED,
                                             relay.HIGH)},
            now=lambda: self.now, monotonic=lambda: self.mono,
            trust=lambda high_water=None: clock.Trust(self.trusted,
                                                      "under test"),
            readings=self.readings,
            switches=lambda: files.read_switches(switches),
            state_path=str(self.tmp / "state.json"),
            published_path=str(self.tmp / "published.json"),
            high_water_path=str(self.tmp / "hw.json"),
            publish=publish, boot=self.boot,
            prune=lambda _now: None, balance_path=self.record,
            end_push=lambda seen: override.end_push_if_unchanged(
                seen, path=switches))

    def advance(self, seconds):
        self.now += datetime.timedelta(seconds=seconds)
        self.mono += seconds

    @property
    def fields(self):
        return self.published["fields"]

    def request(self):
        """The request on file, or None."""
        try:
            with open(self.files["request_file"]) as handle:
                return json.load(handle)
        except FileNotFoundError:
            return None

    def state(self):
        try:
            with open(self.files["state_file"]) as handle:
                return json.load(handle)
        except FileNotFoundError:
            return None

    def carry_out(self, result=vedirect.WRITE_OK):
        """Do what the collector does with the request on file: record its
        id, set the charger when written, and publish the outcome."""
        request = self.request()
        vedirect.write_record(self.files["record_file"], request["id"],
                              request["id"], result)
        if result == vedirect.WRITE_OK:
            self.charger["cfg_absorption_time_h"] = request[
                "absorption_time_hours"]
        self.charger["cfg_write_id"] = float(request["id"])
        self.charger["cfg_write_result"] = result


def passes(world, machine, seconds, step=60.0):
    for _ in range(int(seconds // step)):
        world.advance(step)
        machine.once()


def test_a_loop_does_not_start_with_a_block_it_cannot_use(tmp_path):
    world = World(tmp_path, node=Node(tmp_path, absorbing=block(
        tmp_path, long_hours=12)))
    with pytest.raises(SpecError, match="long_hours"):
        world.machine()


def test_a_charge_below_98_asks_for_the_long_time(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    world.machine().once()
    request = world.request()
    assert (request["id"], request["absorption_time_hours"]) == (1, 8.0)
    assert (request["boot_id"], request["monotonic"]) == (BOOT, 1000.0)
    assert world.fields["absorption_reason"] == "long: charge below 98%"
    assert world.fields["absorption_target_hours"] == 8.0
    assert world.state()["target"] == LONG


def test_a_full_pack_with_no_balance_due_asks_for_the_short_time(tmp_path):
    world = World(tmp_path, soc=99.0, last_balance=DAY)
    world.machine().once()
    assert world.request()["absorption_time_hours"] == 2.0
    assert world.fields["absorption_reason"] == (
        "short: charge 98% or more, no top balance due")
    assert world.fields["absorption_target_hours"] == 2.0
    assert world.state()["target"] == SHORT


@pytest.mark.parametrize("last_balance", [20 * DAY, None])
def test_a_top_balance_due_asks_for_the_long_time_on_a_full_pack(
        tmp_path, last_balance):
    world = World(tmp_path, soc=100.0, charger_hours=2.0,
                  last_balance=last_balance)
    world.machine().once()
    assert world.request()["absorption_time_hours"] == 8.0
    assert world.fields["absorption_reason"] == "long: top balance due"


def test_the_band_keeps_a_short_target_down_to_95(tmp_path):
    world = World(tmp_path, soc=99.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    assert world.request()["absorption_time_hours"] == 2.0
    world.carry_out()
    passes(world, machine, 7 * HOUR)
    for soc in (97.9, 95.0):
        world.soc = soc
        passes(world, machine, HOUR)
        assert world.request()["id"] == 1
        assert world.fields["absorption_target_hours"] == 2.0
        assert world.fields["absorption_reason"] == (
            "short: charge from 95% to 98%, no top balance due")
    world.soc = 94.9
    passes(world, machine, 60)
    assert (world.request()["id"],
            world.request()["absorption_time_hours"]) == (2, 8.0)


def test_the_band_keeps_a_long_target_up_to_98(tmp_path):
    world = World(tmp_path, soc=90.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out()
    passes(world, machine, 7 * HOUR)
    world.soc = 97.9
    passes(world, machine, HOUR)
    assert world.request()["id"] == 1
    world.soc = 98.0
    passes(world, machine, 60)
    assert world.request()["absorption_time_hours"] == 2.0


def test_the_target_changes_at_most_once_in_six_hours(tmp_path):
    world = World(tmp_path, soc=99.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out()
    world.soc = 50.0
    passes(world, machine, 6 * HOUR - 60)
    assert world.request()["id"] == 1
    assert world.fields["absorption_target_hours"] == 2.0
    assert world.fields["absorption_reason"] == (
        "hold: wants long, one change in 6 h at most")
    passes(world, machine, 60)
    assert (world.request()["id"],
            world.request()["absorption_time_hours"]) == (2, 8.0)
    assert world.fields["absorption_reason"] == "long: charge below 98%"


def pushed(tmp_path, **world):
    """A world whose node can push to top balance, with a push started at
    noon that runs for five days."""
    world = World(tmp_path, node=Node(tmp_path, pushing=True), **world)
    override.start_push(NOON.timestamp(), 5 * DAY,
                        path=str(tmp_path / "switches.json"))
    return world


def test_a_push_to_top_balance_keeps_the_long_time_on_a_full_pack(tmp_path):
    """A push runs, no top balance is due, the pack reads 99% and the
    charger holds 8 h: no request for 2 h is left."""
    world = pushed(tmp_path, soc=99.0, charger_hours=8.0, last_balance=DAY)
    machine = world.machine()
    passes(world, machine, 2 * DAY, step=600.0)
    assert world.fields["push_active"] == 1.0
    assert world.fields["balance_due"] == 0.0
    assert world.request() is None
    assert world.fields["absorption_target_hours"] == 8.0
    assert world.fields["absorption_reason"] == (
        "long: a push to top balance runs")
    assert world.state()["target"] == LONG


def test_a_push_to_top_balance_asks_for_the_long_time(tmp_path):
    world = pushed(tmp_path, soc=99.0, charger_hours=2.0, last_balance=DAY)
    world.machine().once()
    assert world.request()["absorption_time_hours"] == 8.0
    assert world.fields["absorption_reason"] == (
        "long: a push to top balance runs")


def test_a_full_pack_goes_short_once_the_push_ends(tmp_path):
    world = pushed(tmp_path, soc=99.0, charger_hours=8.0, last_balance=DAY)
    machine = world.machine()
    passes(world, machine, 7 * HOUR, step=600.0)
    override.stop_push(path=str(tmp_path / "switches.json"))
    passes(world, machine, 60)
    assert world.fields["push_active"] == 0.0
    assert world.request()["absorption_time_hours"] == 2.0


def test_the_first_target_the_charger_holds_is_kept_with_no_request(
        tmp_path):
    """No state file, and the charger already holds the target: the target
    is kept and its hold starts, and nothing is asked."""
    world = World(tmp_path, soc=60.0, charger_hours=8.01, last_balance=DAY)
    machine = world.machine()
    machine.once()
    assert world.request() is None
    assert world.state() == {"target": LONG, "changed_monotonic": 1000.0,
                             "last_id": None, "backoff": 0, "boot_id": BOOT}
    assert world.fields["absorption_target_hours"] == 8.0
    assert world.fields["absorption_in_sync"] == 1.0
    assert "absorption_last_request_age_s" not in world.fields
    # The hold started with it.
    world.soc = 99.0
    passes(world, machine, 6 * HOUR - 60)
    assert world.request() is None
    assert world.fields["absorption_reason"].startswith("hold: wants short")
    passes(world, machine, 60)
    assert world.request()["absorption_time_hours"] == 2.0


@pytest.mark.parametrize("hours, age", [(None, 1.0), (8.0, 601.0)])
def test_the_first_target_is_asked_for_without_a_fresh_charger_reading(
        tmp_path, hours, age):
    world = World(tmp_path, soc=60.0, last_balance=DAY)
    if hours is None:
        world.charger = None
    world.charger_age = age
    world.machine().once()
    assert world.request()["absorption_time_hours"] == 8.0


def test_a_changed_target_is_asked_for_though_the_charger_holds_it(tmp_path):
    """Only the first target is taken from the charger. A change is always
    asked for, and the collector skips a time the charger already holds."""
    world = World(tmp_path, soc=99.0, charger_hours=8.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out()
    passes(world, machine, 6 * HOUR - 60)
    assert world.request()["id"] == 1
    # Set by hand to the time the next target wants.
    world.charger["cfg_absorption_time_h"] = 8.0
    world.soc = 50.0
    passes(world, machine, 60)
    assert (world.request()["id"],
            world.request()["absorption_time_hours"]) == (2, 8.0)


def test_a_charger_that_keeps_failing_is_asked_less_and_less_often(tmp_path):
    """Hourly would be 73 requests in three days. The wait doubles with
    each failure in a row, from 2 h up to 24 h."""
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    seen = set()
    for _ in range(int(3 * DAY // 600)):
        machine.once()
        request = world.request()
        if request["id"] not in seen:
            seen.add(request["id"])
            world.carry_out(vedirect.WRITE_FAILED)
        world.advance(600.0)
    assert len(seen) == 6
    assert world.state()["backoff"] == 5


def test_the_wait_after_failed_requests_doubles_up_to_a_day(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_FAILED)
    left_at = [world.mono]
    for _ in range(int(6 * DAY // 600)):
        world.advance(600.0)
        machine.once()
        request = world.request()
        if request["monotonic"] != left_at[-1]:
            left_at.append(request["monotonic"])
            world.carry_out(vedirect.WRITE_FAILED)
    gaps = [(b - a) / HOUR for a, b in zip(left_at, left_at[1:])]
    assert gaps[:7] == [2.0, 4.0, 8.0, 16.0, 24.0, 24.0, 24.0]


def test_a_skipped_request_keeps_the_hourly_wait_after_failures(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 2 * HOUR)
    assert world.request()["id"] == 2
    world.carry_out(vedirect.WRITE_SKIPPED)
    passes(world, machine, HOUR)
    assert world.request()["id"] == 3
    assert world.state()["backoff"] == 0


def test_the_wait_starts_again_after_a_write_goes_through(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 2 * HOUR)
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 4 * HOUR)
    assert world.request()["id"] == 3
    world.carry_out()
    # Set back by hand, after a write that went through.
    world.charger["cfg_absorption_time_h"] = 2.0
    passes(world, machine, HOUR)
    assert world.request()["id"] == 4
    assert world.state()["backoff"] == 0


def test_the_wait_starts_again_when_the_target_changes(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 2 * HOUR)
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 4 * HOUR)
    world.carry_out(vedirect.WRITE_FAILED)
    assert world.state()["backoff"] == 2
    world.soc = 99.0
    world.charger["cfg_absorption_time_h"] = 8.0
    passes(world, machine, 60)
    assert world.request()["absorption_time_hours"] == 2.0
    assert world.state()["backoff"] == 0


def test_the_wait_starts_again_when_the_switch_is_turned_off_and_on(
        tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 2 * HOUR)
    world.carry_out(vedirect.WRITE_FAILED)
    assert world.state()["backoff"] == 1
    absorption.write_enabled(world.files["switch_file"], False,
                             world.files["request_file"])
    absorption.write_enabled(world.files["switch_file"], True,
                             world.files["request_file"])
    passes(world, machine, 60)
    assert world.request()["id"] == 3
    assert world.state()["backoff"] == 0
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 2 * HOUR - 60)
    assert world.request()["id"] == 3
    passes(world, machine, 60)
    assert world.request()["id"] == 4


def test_the_wait_after_failures_is_kept_across_a_restart(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_FAILED)
    passes(world, machine, 2 * HOUR)
    world.carry_out(vedirect.WRITE_FAILED)
    again = world.machine()
    passes(world, again, 4 * HOUR - 60)
    assert world.request()["id"] == 2
    passes(world, again, 60)
    assert world.request()["id"] == 3


@pytest.mark.parametrize("backoff, failed, wait", [
    (0, False, HOUR), (5, False, HOUR), (0, True, 2 * HOUR),
    (1, True, 4 * HOUR), (3, True, 16 * HOUR), (4, True, DAY),
    (10 ** 9, True, DAY), (-3, True, 2 * HOUR), (None, True, 2 * HOUR),
])
def test_the_wait_doubles_for_each_failed_request(backoff, failed, wait):
    assert absorption.resend_wait(backoff, failed) == wait


def test_only_a_failure_of_the_request_that_stands_counts():
    standing = absorption.Standing(7, 800, 10.0)

    def reads(write_id, result):
        return absorption.Charger(2.0, 255.0, write_id, result)
    assert absorption.failed_request(reads(7, vedirect.WRITE_FAILED),
                                     standing)
    assert not absorption.failed_request(reads(6, vedirect.WRITE_FAILED),
                                         standing)
    assert not absorption.failed_request(reads(7, vedirect.WRITE_SKIPPED),
                                         standing)
    assert not absorption.failed_request(reads(None, None), standing)
    assert not absorption.failed_request(reads(7, vedirect.WRITE_FAILED),
                                         None)


def test_a_target_in_step_with_the_charger_asks_nothing_more(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out()
    passes(world, machine, 3 * DAY, step=600.0)
    assert world.request()["id"] == 1
    assert world.fields["absorption_in_sync"] == 1.0
    assert world.fields["absorption_charger_hours"] == 8.0
    assert world.fields["absorption_last_result"] == vedirect.WRITE_OK


@pytest.mark.parametrize("result", [vedirect.WRITE_SKIPPED, None])
def test_a_charger_still_off_target_is_asked_again_after_an_hour(
        tmp_path, result):
    """A request the collector skipped or never saw is asked again once it
    is an hour old, with a higher id, and not before."""
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    if result is not None:
        world.carry_out(result)
    passes(world, machine, HOUR - 60)
    assert world.request()["id"] == 1
    assert world.fields["absorption_in_sync"] == 0.0
    assert world.fields["absorption_last_request_age_s"] == HOUR - 60
    passes(world, machine, 60)
    request = world.request()
    assert (request["id"], request["absorption_time_hours"]) == (2, 8.0)
    assert request["monotonic"] == world.mono
    assert world.fields["absorption_last_request_age_s"] == 0.0
    passes(world, machine, HOUR - 60)
    assert world.request()["id"] == 2


def test_a_charger_with_no_reading_is_not_asked_again(tmp_path):
    world = World(tmp_path, soc=60.0, last_balance=DAY)
    world.charger = None
    machine = world.machine()
    machine.once()
    assert world.request()["id"] == 1
    passes(world, machine, 3 * HOUR, step=600.0)
    assert world.request()["id"] == 1
    assert "absorption_charger_hours" not in world.fields
    assert world.fields["absorption_in_sync"] == 0.0


def test_a_stale_charger_reading_counts_as_none(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.charger_age = absorption.CHARGER_STALE_SECONDS + 1
    passes(world, machine, 2 * HOUR, step=600.0)
    assert world.request()["id"] == 1
    assert "absorption_charger_hours" not in world.fields


def test_a_request_turned_off_and_on_again_is_asked_for_at_once(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    absorption.write_enabled(world.files["switch_file"], False,
                             world.files["request_file"])
    passes(world, machine, 60)
    assert world.request() is None
    absorption.write_enabled(world.files["switch_file"], True,
                             world.files["request_file"])
    passes(world, machine, 60)
    assert world.request()["id"] == 2


@pytest.mark.parametrize("battery", [8.0, 0.0, 254.0])
def test_a_charger_not_user_defined_gets_no_request(tmp_path, battery):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, battery=battery,
                  last_balance=DAY)
    machine = world.machine()
    passes(world, machine, 2 * HOUR, step=600.0)
    assert world.request() is None
    assert world.state() is None
    assert world.fields["absorption_reason"] == (
        "not user-defined: battery type %g" % battery)
    assert "absorption_target_hours" not in world.fields


def test_a_charger_put_back_on_user_defined_is_managed_again(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, battery=8.0,
                  last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.charger["cfg_battery_type"] = 255.0
    passes(world, machine, 60)
    assert world.request()["absorption_time_hours"] == 8.0


def nothing_happened(world):
    assert world.request() is None
    assert world.state() is None
    assert "absorption_target_hours" not in world.fields


def test_a_manager_turned_off_does_nothing(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    files.write_json(world.files["switch_file"], {"enabled": False})
    machine = world.machine()
    passes(world, machine, 2 * HOUR, step=600.0)
    nothing_happened(world)
    assert world.fields["absorption_enabled"] == 0.0
    assert world.fields["absorption_reason"] == "disabled"
    assert world.fields["absorption_charger_hours"] == 2.0


def leftover_request(world):
    """The manager off, and a request on the card that the off switch
    failed to take away."""
    files.write_json(world.files["switch_file"], {"enabled": False})
    absorption.write_request(world.files["request_file"], 8.0, 3,
                             now=world.mono, boot=BOOT)


@pytest.mark.parametrize("trusted, soc", [(True, 60.0), (False, 60.0),
                                          (True, None)])
def test_a_request_left_while_the_manager_is_off_is_taken_away(
        tmp_path, trusted, soc):
    """Whatever else the pass can judge, the clock and the readings aside."""
    world = World(tmp_path, trusted=trusted, soc=soc, charger_hours=2.0,
                  last_balance=DAY)
    leftover_request(world)
    world.machine().once()
    assert world.request() is None
    assert world.fields["absorption_reason"] == "disabled"


def test_a_request_that_cannot_be_taken_away_is_reported_once_and_retried(
        tmp_path, capsys):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    files.write_json(world.files["switch_file"], {"enabled": False})
    # A directory where the request file goes cannot be removed as a file.
    os.mkdir(world.files["request_file"])
    (pathlib.Path(world.files["request_file"]) / "held").write_text("x")
    machine = world.machine()
    passes(world, machine, 600.0)
    assert capsys.readouterr().err.count(
        "could not withdraw the absorption time request") == 1
    assert world.fields["absorption_reason"] == "disabled"
    (pathlib.Path(world.files["request_file"]) / "held").unlink()
    os.rmdir(world.files["request_file"])
    leftover_request(world)
    passes(world, machine, 60)
    assert world.request() is None
    os.mkdir(world.files["request_file"])
    (pathlib.Path(world.files["request_file"]) / "held").write_text("x")
    passes(world, machine, 60)
    assert capsys.readouterr().err.count(
        "could not withdraw the absorption time request") == 1


def test_a_manager_that_is_on_leaves_its_request_alone(tmp_path):
    where = a_waiting_request(tmp_path)
    assert absorption.clear_request_if_off(where["request_file"],
                                           where["switch_file"]) is False
    assert os.path.exists(where["request_file"])
    files.write_json(where["switch_file"], {"enabled": False})
    assert absorption.clear_request_if_off(where["request_file"],
                                           where["switch_file"]) is True
    assert not os.path.exists(where["request_file"])
    assert absorption.clear_request_if_off(where["request_file"],
                                           where["switch_file"]) is True


def test_a_switch_turned_off_during_a_write_that_fails_leaves_no_request(
        tmp_path, monkeypatch):
    """The write puts the request on the card and then raises. The switch
    went off meanwhile, so the request is taken away all the same."""
    where = paths(tmp_path)
    real = absorption.write_request

    def written_then_failed(path, *args, **kwargs):
        real(path, *args, **kwargs)
        files.write_json(where["switch_file"], {"enabled": False})
        raise OSError("the card failed after the rename")
    monkeypatch.setattr(absorption, "write_request", written_then_failed)
    with pytest.raises(OSError, match="after the rename"):
        absorption.write_request_unless_off(
            where["request_file"], 8.0, 4, where["switch_file"], now=10.0,
            boot=BOOT)
    assert not os.path.exists(where["request_file"])


def test_a_write_that_fails_with_the_manager_on_keeps_what_it_wrote(
        tmp_path, monkeypatch):
    where = paths(tmp_path)
    real = absorption.write_request

    def written_then_failed(path, *args, **kwargs):
        real(path, *args, **kwargs)
        raise OSError("the card failed after the rename")
    monkeypatch.setattr(absorption, "write_request", written_then_failed)
    with pytest.raises(OSError):
        absorption.write_request_unless_off(
            where["request_file"], 8.0, 4, where["switch_file"], now=10.0,
            boot=BOOT)
    assert os.path.exists(where["request_file"])


#: Deeper than the JSON parser goes.
NESTED = "[" * 200000 + "]" * 200000


def test_files_nested_too_deep_read_as_damaged(tmp_path):
    where = paths(tmp_path)
    for key in ("request_file", "record_file", "state_file", "switch_file"):
        pathlib.Path(where[key]).write_text(NESTED)
    assert files.read_json(where["request_file"]) is None
    assert absorption.highest_id(where["request_file"],
                                 where["record_file"]) is None
    assert absorption.standing_request(where["request_file"], BOOT,
                                       10.0) is None
    assert absorption.read_state(where["state_file"], BOOT) == {
        "target": None, "changed": None, "last_id": None, "backoff": 0}
    assert absorption.read_enabled(where["switch_file"]) is False


def test_a_state_file_nested_too_deep_does_not_stop_the_manager(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    pathlib.Path(world.files["state_file"]).write_text(NESTED)
    pathlib.Path(world.files["request_file"]).write_text(NESTED)
    world.machine().once()
    assert world.request()["absorption_time_hours"] == 8.0


def test_a_damaged_switch_does_nothing(tmp_path):
    world = World(tmp_path, soc=60.0, last_balance=DAY)
    pathlib.Path(world.files["switch_file"]).write_text("{")
    world.machine().once()
    nothing_happened(world)
    assert world.fields["absorption_enabled"] == 0.0


def test_an_untrusted_clock_does_nothing(tmp_path):
    world = World(tmp_path, trusted=False, soc=60.0, last_balance=DAY)
    machine = world.machine()
    passes(world, machine, 2 * HOUR, step=600.0)
    nothing_happened(world)
    assert world.fields["absorption_reason"] == "clock untrusted"
    assert world.fields["absorption_enabled"] == 1.0


@pytest.mark.parametrize("soc, age", [(None, 1.0), (60.0, 601.0),
                                      (float("nan"), 1.0), (101.0, 1.0)])
def test_no_fresh_state_of_charge_does_nothing(tmp_path, soc, age):
    world = World(tmp_path, soc=soc, last_balance=DAY)
    world.soc_age = age
    world.machine().once()
    nothing_happened(world)
    assert world.fields["absorption_reason"] == "no reading: state of charge"


def test_no_charge_reading_keeps_the_target_as_it_was(tmp_path):
    world = World(tmp_path, soc=99.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out()
    world.soc_age = 601.0
    passes(world, machine, 8 * HOUR, step=600.0)
    assert world.request()["id"] == 1
    assert world.fields["absorption_target_hours"] == 2.0
    assert world.fields["absorption_reason"] == "no reading: state of charge"


def test_a_top_balance_that_cannot_be_read_does_nothing(tmp_path,
                                                        monkeypatch):
    def broken(self, mono, wall, readings):
        raise RuntimeError("tracker under test")
    monkeypatch.setattr(balance.Tracker, "observe", broken)
    world = World(tmp_path, soc=60.0, last_balance=DAY)
    world.machine().once()
    nothing_happened(world)
    assert world.fields["absorption_reason"] == "no reading: top balance"


def test_a_dry_run_leaves_no_request_and_no_state(tmp_path):
    world = World(tmp_path, soc=60.0, last_balance=DAY)
    world.machine().once(apply=False, persist=False)
    assert world.request() is None
    assert world.state() is None


def test_a_switch_turned_off_during_the_pass_leaves_no_request(
        tmp_path, monkeypatch):
    """Off lands after the pass read the switch and before the request is
    written. No request stands, and the target is not kept."""
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    real = absorption.step

    def then_off(*args, **kwargs):
        taken = real(*args, **kwargs)
        absorption.write_enabled(world.files["switch_file"], False,
                                 world.files["request_file"])
        return taken
    monkeypatch.setattr(absorption, "step", then_off)
    world.machine().once()
    assert world.request() is None
    assert world.fields["absorption_reason"] == "disabled"
    assert world.fields["absorption_enabled"] == 0.0
    assert (world.state() or {}).get("target") is None


def test_a_switch_turned_off_during_the_write_leaves_no_request(
        tmp_path, monkeypatch):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    real = absorption.write_request

    def then_off(*args, **kwargs):
        real(*args, **kwargs)
        files.write_json(world.files["switch_file"], {"enabled": False})
    monkeypatch.setattr(absorption, "write_request", then_off)
    machine = world.machine()
    machine.once()
    assert world.request() is None
    assert (world.state() or {}).get("target") is None
    # The id may have been seen while the request stood, so it is not
    # used again.
    monkeypatch.setattr(absorption, "write_request", real)
    files.write_json(world.files["switch_file"], {"enabled": True})
    passes(world, machine, 60)
    assert world.request()["id"] == 2


# -- across a restart ------------------------------------------------------------

def test_a_restart_keeps_the_target_and_the_hold(tmp_path):
    world = World(tmp_path, soc=99.0, last_balance=DAY)
    world.machine().once()
    world.carry_out()
    world.advance(HOUR)
    world.soc = 50.0
    again = world.machine()
    again.once()
    assert world.request()["id"] == 1
    assert world.fields["absorption_target_hours"] == 2.0
    assert world.fields["absorption_reason"].startswith("hold: wants long")
    passes(world, again, 5 * HOUR)
    assert world.request()["absorption_time_hours"] == 8.0


def test_a_reboot_keeps_the_target_and_not_the_hold(tmp_path):
    """The stamp of the last change is on a clock that starts again at each
    boot, so another boot keeps the target and drops the stamp."""
    world = World(tmp_path, soc=99.0, last_balance=DAY)
    world.machine().once()
    world.carry_out()
    world.boot = "another-boot"
    world.mono = 50.0
    world.soc = 97.0
    world.machine().once()
    assert world.request()["id"] == 1
    assert world.fields["absorption_target_hours"] == 2.0
    world.soc = 50.0
    world.advance(60)
    world.machine().once()
    assert (world.request()["id"],
            world.request()["absorption_time_hours"]) == (2, 8.0)


@pytest.mark.parametrize("text", ["", "{", "[]", '{"target": "sideways"}',
                                  '{"target": 1, "last_id": "x"}'])
def test_a_damaged_state_file_reads_as_no_target(tmp_path, text):
    world = World(tmp_path, soc=97.0, charger_hours=2.0, last_balance=DAY)
    pathlib.Path(world.files["state_file"]).write_text(text)
    world.machine().once()
    # With no target before, a charge under 98% is long.
    assert world.request()["absorption_time_hours"] == 8.0


def test_the_state_is_written_only_when_it_changes(tmp_path, monkeypatch):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    writes = []
    real = absorption.write_state

    def counted(path, state, boot):
        writes.append(dict(state))
        real(path, state, boot)
    monkeypatch.setattr(absorption, "write_state", counted)
    machine = world.machine()
    machine.once()
    world.carry_out()
    passes(world, machine, 2 * DAY, step=60.0)
    assert writes == [{"target": LONG, "changed": 1000.0, "last_id": 1,
                       "backoff": 0}]
    assert world.state() == {"target": LONG, "changed_monotonic": 1000.0,
                             "last_id": 1, "backoff": 0, "boot_id": BOOT}


@pytest.mark.parametrize("seed, first", [
    ({"record": (41, 41)}, 42),
    ({"record": (41, -1)}, 42),
    ({"request": 57}, 58),
    ({"charger": 70.0}, 71),
    ({"state": 90}, 91),
    ({"record": (41, 41), "request": 30, "charger": 12.0, "state": 5}, 42),
    ({}, 1),
])
def test_request_ids_continue_above_every_id_known(tmp_path, seed, first):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    if "record" in seed:
        vedirect.write_record(world.files["record_file"], seed["record"][0],
                              seed["record"][1], vedirect.WRITE_OK)
    if "request" in seed:
        absorption.write_request(world.files["request_file"], 2.0,
                                 seed["request"], now=1.0, boot="old-boot")
    if "charger" in seed:
        world.charger["cfg_write_id"] = seed["charger"]
    if "state" in seed:
        files.write_json(world.files["state_file"], {
            "target": None, "last_id": seed["state"]})
    world.machine().once()
    assert world.request()["id"] == first


def test_ids_continue_above_a_refused_id_the_record_names(tmp_path):
    """A refused request does not use up its id, so the record's outcome
    can name an id above the one handled. The next id is above both."""
    where = paths(tmp_path)
    vedirect.write_record(where["record_file"], 5, 60, vedirect.WRITE_REFUSED)
    assert absorption.highest_id(where["request_file"],
                                 where["record_file"]) == 60
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    world.machine().once()
    assert world.request()["id"] == 61


def test_a_request_stamped_later_than_now_has_no_age(tmp_path):
    where = paths(tmp_path)
    absorption.write_request(where["request_file"], 8.0, 4, now=500.0,
                             boot=BOOT)
    assert absorption.standing_request(where["request_file"], BOOT,
                                       400.0) == absorption.Standing(
                                           4, 800, None)
    assert absorption.standing_request(where["request_file"], BOOT,
                                       600.0) == absorption.Standing(
                                           4, 800, 100.0)
    assert absorption.standing_request(where["request_file"], "another",
                                       600.0) == absorption.Standing(
                                           4, 800, None)


def test_a_request_stamped_later_than_now_is_asked_for_again(tmp_path):
    """A stamp from later in the same boot cannot be aged, so it does not
    count as a young request that is still waiting."""
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    absorption.write_request(world.files["request_file"], 8.0, 4,
                             now=world.mono + 50.0, boot=BOOT)
    files.write_json(world.files["state_file"], {"target": LONG,
                                                 "last_id": 4})
    world.machine().once()
    assert world.request()["id"] == 5


def test_the_state_file_is_written_readable_by_all_and_synced(
        tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    calls = []
    real = files.write_json

    def seen(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)
    monkeypatch.setattr(files, "write_json", seen)
    absorption.write_state(path, {"target": LONG, "changed": 1.0,
                                  "last_id": 3, "backoff": 2}, BOOT)
    assert calls == [{"mode": 0o644, "durable": True}]
    assert os.stat(path).st_mode & 0o777 == 0o644
    assert absorption.read_state(path, BOOT) == {
        "target": LONG, "changed": 1.0, "last_id": 3, "backoff": 2}


@pytest.mark.parametrize("value, backoff", [
    (3, 3), (10 ** 6, absorption.MAX_BACKOFF), (-1, 0), ("2", 0), (1.5, 0),
    (None, 0)])
def test_a_backoff_on_file_is_read_within_its_limits(tmp_path, value,
                                                     backoff):
    path = str(tmp_path / "state.json")
    files.write_json(path, {"target": LONG, "backoff": value})
    assert absorption.read_state(path, BOOT)["backoff"] == backoff


def test_a_damaged_record_leaves_the_ids_to_the_request_file(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    pathlib.Path(world.files["record_file"]).write_text("{")
    absorption.write_request(world.files["request_file"], 2.0, 7, now=1.0,
                             boot="old-boot")
    world.machine().once()
    assert world.request()["id"] == 8


def test_request_ids_keep_rising_across_restarts(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    seen = []
    for _ in range(4):
        machine = world.machine()
        machine.once()
        seen.append(world.request()["id"])
        world.advance(HOUR)
    assert seen == [1, 2, 3, 4]


# -- failures ----------------------------------------------------------------------

def test_a_request_that_cannot_be_written_is_reported_once_and_tried_again(
        tmp_path, capsys):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    os.mkdir(world.files["request_file"])
    machine = world.machine()
    passes(world, machine, 600.0)
    assert capsys.readouterr().err.count("absorption time request") == 1
    assert world.fields["absorption_reason"] == "failed, see the controller log"
    assert (world.state() or {}).get("target") is None
    os.rmdir(world.files["request_file"])
    passes(world, machine, 60)
    assert world.request()["absorption_time_hours"] == 8.0
    assert world.state()["target"] == LONG


def test_a_state_that_cannot_be_kept_does_not_stop_the_request(
        tmp_path, capsys):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    os.mkdir(world.files["state_file"])
    machine = world.machine()
    passes(world, machine, 600.0)
    assert world.request()["id"] == 1
    assert capsys.readouterr().err.count("absorption time state") == 1


def test_a_failure_of_the_manager_does_not_stop_it_controlling(
        tmp_path, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise RuntimeError("manager under test")
    monkeypatch.setattr(absorption, "step", broken)
    world = World(tmp_path, soc=60.0, last_balance=DAY)
    machine = world.machine()
    passes(world, machine, 600.0)
    assert set(world.published["loads"]) == {"cameras"}
    assert world.fields["absorption_reason"] == "failed, see the controller log"
    assert capsys.readouterr().err.count("manager under test") == 1


# -- what is published -----------------------------------------------------------

def test_every_published_field_is_named(tmp_path):
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY)
    machine = world.machine()
    machine.once()
    world.carry_out(vedirect.WRITE_SKIPPED)
    passes(world, machine, 60)
    named = {key for key in world.fields if key.startswith("absorption")}
    assert named == set(absorption.PUBLISHED_FIELDS)
    assert world.fields["absorption_last_result"] == vedirect.WRITE_SKIPPED
    for key in absorption.PUBLISHED_FIELDS:
        value = world.fields[key]
        assert isinstance(value, str if key == "absorption_reason"
                          else float), key


def test_a_node_with_no_absorption_block_publishes_no_absorption_field(
        tmp_path):
    world = World(tmp_path, soc=60.0, last_balance=DAY,
                  node=Node(tmp_path, absorbing=False))
    world.machine().once()
    assert not set(world.fields) & set(absorption.PUBLISHED_FIELDS)
    assert world.request() is None


def test_the_published_fields_are_the_ones_named():
    assert set(absorption.PUBLISHED_FIELDS) == {
        "absorption_enabled", "absorption_target_hours",
        "absorption_charger_hours", "absorption_in_sync",
        "absorption_last_result", "absorption_reason",
        "absorption_last_request_age_s"}


# -- one pass, by itself ----------------------------------------------------------

def charger(hours=8.0, battery=255.0):
    return absorption.Charger(hours, battery, None, None)


@pytest.mark.parametrize("enabled, trusted, battery, soc, due, reason", [
    (False, True, 255.0, 60.0, False, "disabled"),
    (True, False, 255.0, 60.0, False, "clock untrusted"),
    (True, True, 8.0, 60.0, False, "not user-defined: battery type 8"),
    (True, True, 255.0, None, False, "no reading: state of charge"),
    (True, True, 255.0, 60.0, None, "no reading: top balance"),
])
def test_a_pass_that_cannot_judge_keeps_the_target_and_writes_nothing(
        enabled, trusted, battery, soc, due, reason):
    taken = absorption.step(soc, due, 5000.0, None, SHORT, enabled=enabled,
                            trusted=trusted, charger=charger(8.0, battery))
    assert taken == absorption.Step(SHORT, 2.0, False, False, reason)


@pytest.mark.parametrize("due", [False, True, None])
def test_a_pass_with_a_push_running_wants_the_long_time(due):
    taken = absorption.step(99.0, due, 5000.0, None, None, pushing=True,
                            charger=charger(2.0))
    assert taken == absorption.Step(LONG, 8.0, True, True,
                                    "long: a push to top balance runs")


@pytest.mark.parametrize("hours, write", [
    (8.0, False), (7.99, False), (7.98, True), (None, True)])
def test_a_first_target_is_asked_for_unless_the_charger_holds_it(hours,
                                                                 write):
    taken = absorption.step(60.0, False, 5000.0, None, None,
                            charger=charger(hours))
    assert (taken.target, taken.change, taken.write) == (LONG, True, write)


def test_a_changed_target_is_asked_for_whatever_the_charger_holds():
    taken = absorption.step(60.0, False, 5000.0, None, SHORT,
                            charger=charger(8.0))
    assert (taken.target, taken.change, taken.write) == (LONG, True, True)


def test_a_pass_with_an_unknown_battery_type_still_decides():
    taken = absorption.step(60.0, False, 5000.0, None, None,
                            charger=charger(None, None))
    assert (taken.target, taken.change, taken.write) == (LONG, True, True)


@pytest.mark.parametrize("hours, standing, write", [
    (2.0, None, True),
    (8.01, None, False),
    (7.98, None, True),
    (2.0, absorption.Standing(3, 800, 3599.0), False),
    (2.0, absorption.Standing(3, 800, 3600.0), True),
    (2.0, absorption.Standing(3, 200, 10.0), True),
    (2.0, absorption.Standing(3, 800, None), True),
    (2.0, absorption.Standing(3, 800, -5.0), True),
])
def test_a_pass_asks_again_only_for_a_charger_off_target_with_no_young_request(
        hours, standing, write):
    taken = absorption.step(60.0, False, 5000.0, 1000.0, LONG,
                            charger=charger(hours), standing=standing)
    assert (taken.target, taken.change, taken.write) == (LONG, False, write)


def test_in_sync_is_within_the_least_change_the_collector_writes():
    assert absorption.in_sync(8.0, 8.0)
    assert absorption.in_sync(8.01, 8.0)
    assert not absorption.in_sync(8.02, 8.0)
    assert not absorption.in_sync(None, 8.0)
    assert not absorption.in_sync(8.0, None)


# -- the node file, the page and the command line --------------------------------

def absorbing_node(tmp_path, absorbing=True):
    """A node file with the pack, the charger and its write channel, a
    camera ladder, a balance block and, with `absorbing`, the manager."""
    where = paths(tmp_path)
    body = NODE_HEADER + (
        "  - name: mppt\n    driver: vedirect\n    mode: resident\n"
        "    params:\n      port: /dev/null\n      request_file: %s\n"
        "      record_file: %s\n" % (where["request_file"],
                                     where["record_file"]))
    body += "control:\n  enabled: true\n  relay_trigger: high\n"
    body += BALANCE_BLOCK
    if absorbing:
        body += ("  absorption:\n"
                 "    source: {device: bms, field: state_of_charge_pct}\n"
                 "    charger: mppt\n    request_file: %s\n"
                 "    switch_file: %s\n    state_file: %s\n"
                 % (where["request_file"], where["switch_file"],
                    where["state_file"]))
    body += ("  loads:\n    cameras:\n      type: dc_branch\n"
             "      control_pin: 23\n      polarity: energize_to_shed\n")
    body += LADDER
    path = tmp_path / "node.yaml"
    path.write_text(body)
    return path


def test_the_node_file_block_is_the_one_the_loop_reads(tmp_path):
    node = config.load(str(absorbing_node(tmp_path)),
                       known_drivers=drivers.names())
    parsed = spec.load_absorption(node, spec.load_control(node))
    assert {key: parsed[key] for key in paths(tmp_path)} == paths(tmp_path)


def a_waiting_request(tmp_path):
    where = paths(tmp_path)
    absorption.write_request(where["request_file"], 8.0, 3, now=1.0,
                             boot=BOOT)
    return where


@pytest.fixture
def absorbing_page(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    served_paths = page.Paths(
        str(absorbing_node(tmp_path)),
        switches=str(tmp_path / "switches.json"),
        published=str(tmp_path / "control.json"),
        readings=str(tmp_path / "readings"), boot=BOOT,
        balance=str(tmp_path / "top-balance.json"))
    server = page.Server(("127.0.0.1", 0), page.handler_for(served_paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, served_paths
    server.shutdown()
    server.server_close()


def published_manager(served_paths, **values):
    record = {"passes": 1.0}
    record.update(values)
    files.write_json(served_paths.published, {
        "fields": record, "boot_id": BOOT, "monotonic": files.monotonic(),
        "loads": {"cameras": {"powered": 1.0, "reason": "all tiers clear"}}})


def test_the_page_offers_the_switch_ticked_while_the_manager_is_on(
        absorbing_page):
    server, _ = absorbing_page
    status, text = request(server, "GET", "/")
    assert status == 200
    assert "<b>Charger absorption time</b>" in text
    assert ("<input type=checkbox name=state value=on checked "
            "onchange='this.form.submit()'> Set the absorption time") in text
    assert ("asks the charger for 8 hours of absorption while the pack reads "
            "under 98% or a top balance is due or a push to top balance "
            "runs, and for 2 hours once it reads 98% or more with none "
            "due.") in text
    assert ("no request is left after that, and one that waits is "
            "withdrawn. The charger keeps the last time it was given. The "
            "controller never changes a voltage.") in text


def test_unticking_the_box_turns_the_manager_off_and_withdraws_the_request(
        absorbing_page, tmp_path):
    server, _ = absorbing_page
    where = a_waiting_request(tmp_path)
    status, _ = request(server, "POST", "/absorption", {})
    assert status == 303
    assert absorption.read_enabled(where["switch_file"]) is False
    assert not os.path.exists(where["request_file"])
    _, text = request(server, "GET", "/")
    assert "name=state value=on onchange" in text


def test_ticking_the_box_turns_the_manager_on(absorbing_page, tmp_path):
    server, _ = absorbing_page
    where = paths(tmp_path)
    absorption.write_enabled(where["switch_file"], False,
                             where["request_file"])
    status, _ = request(server, "POST", "/absorption", {"state": "on"})
    assert status == 303
    assert absorption.read_enabled(where["switch_file"]) is True


@pytest.mark.parametrize("origin", ["http://elsewhere.example", None])
def test_the_switch_is_not_changed_from_another_page(absorbing_page,
                                                     tmp_path, origin):
    server, _ = absorbing_page
    where = a_waiting_request(tmp_path)
    status, _ = request(server, "POST", "/absorption", {}, origin=origin)
    assert status == 403
    assert not os.path.exists(where["switch_file"])
    assert os.path.exists(where["request_file"])


def test_the_switch_is_not_changed_from_another_host_name(absorbing_page,
                                                          tmp_path):
    server, _ = absorbing_page
    status, _ = request(server, "POST", "/absorption", {},
                        origin="http://rebound.example",
                        host_header="rebound.example")
    assert status == 403
    assert not os.path.exists(paths(tmp_path)["switch_file"])


def test_a_switch_state_the_page_does_not_offer_is_refused(absorbing_page,
                                                          tmp_path):
    server, _ = absorbing_page
    status, _ = request(server, "POST", "/absorption", {"state": "maybe"})
    assert status == 400
    assert not os.path.exists(paths(tmp_path)["switch_file"])


def test_a_switch_change_from_the_page_is_logged(absorbing_page, capfd):
    server, _ = absorbing_page
    assert request(server, "POST", "/absorption", {"state": "on"})[0] == 303
    assert capfd.readouterr().err.splitlines() == [
        "control-page: 127.0.0.1 /absorption state=on"]


def test_the_page_shows_what_the_controller_published(absorbing_page):
    server, served_paths = absorbing_page
    published_manager(served_paths, absorption_enabled=1.0,
                      absorption_target_hours=8.0,
                      absorption_charger_hours=2.0, absorption_in_sync=0.0,
                      absorption_reason="long: charge below 98%")
    _, text = request(server, "GET", "/")
    assert ("Target <b>8 hours</b>. The charger holds <b>2.00 h</b>, not in "
            "step. <span class=muted>(long: charge below 98%)</span>") in text
    published_manager(served_paths, absorption_enabled=1.0,
                      absorption_in_sync=0.0,
                      absorption_reason="no reading: state of charge")
    _, text = request(server, "GET", "/")
    assert ("No target yet. No reading from the charger. <span class=muted>"
            "(no reading: state of charge)</span>") in text


def test_the_page_escapes_the_published_reason(absorbing_page):
    server, served_paths = absorbing_page
    published_manager(served_paths, absorption_reason="<b>x</b>")
    _, text = request(server, "GET", "/")
    assert "(&lt;b&gt;x&lt;/b&gt;)" in text


def test_the_page_says_when_the_controller_has_said_nothing(absorbing_page):
    server, _ = absorbing_page
    _, text = request(server, "GET", "/")
    assert "No fresh word from the controller about the absorption" in text


def test_a_node_without_the_manager_shows_no_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    view = page.View(page.Paths(
        str(absorbing_node(tmp_path, absorbing=False)),
        switches=str(tmp_path / "switches.json"),
        published=str(tmp_path / "control.json"),
        readings=str(tmp_path / "readings"), boot=BOOT))
    assert view.absorption is None
    text = page.render(view)
    assert "Charger absorption time" not in text
    assert "action=/absorption" not in text


def test_the_switch_is_refused_on_a_node_without_the_manager(served):
    server, paths_served = served
    status, text = request(server, "POST", "/absorption", {"state": "on"})
    assert status == 400
    assert "no absorption time manager" in text


def run_absorption(tmp_path, *args):
    return run_control(tmp_path, "absorption", *args, "--node",
                       str(tmp_path / "node.yaml"))


def test_absorption_off_writes_the_switch_and_withdraws_the_request(
        tmp_path):
    absorbing_node(tmp_path)
    where = a_waiting_request(tmp_path)
    result = run_absorption(tmp_path, "off")
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "absorption manager: off; the charger keeps the last time written\n")
    assert absorption.read_enabled(where["switch_file"]) is False
    assert not os.path.exists(where["request_file"])


def test_absorption_on_writes_the_switch(tmp_path):
    absorbing_node(tmp_path)
    where = a_waiting_request(tmp_path)
    run_absorption(tmp_path, "off")
    result = run_absorption(tmp_path, "on")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "absorption manager: on\n"
    assert absorption.read_enabled(where["switch_file"]) is True


def test_absorption_status_with_nothing_written_reads_as_on(tmp_path):
    absorbing_node(tmp_path)
    result = run_absorption(tmp_path, "status")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "absorption manager: on (no switch file, which reads as on)",
        "target: none yet",
        "controller: nothing published in this boot, so what the charger "
        "holds is not known here"]


def test_absorption_status_reports_the_target_and_the_charger(tmp_path):
    absorbing_node(tmp_path)
    where = paths(tmp_path)
    absorption.write_state(where["state_file"], {
        "target": LONG, "changed": 5.0, "last_id": 4}, "another-boot")
    run_absorption(tmp_path, "on")
    files.write_json(str(tmp_path / "published.json"), {
        "fields": {"absorption_enabled": 1.0, "absorption_target_hours": 8.0,
                   "absorption_charger_hours": 2.0, "absorption_in_sync": 0.0,
                   "absorption_last_result": -2.0,
                   "absorption_reason": "long: top balance due",
                   "absorption_last_request_age_s": 600.0},
        "boot_id": BOOT, "monotonic": 1.0, "loads": {}})
    result = run_absorption(tmp_path, "status")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "absorption manager: on", "target: long, 8 h",
        "charger: 2.00 h, not in step", "last result: skipped",
        "reason: long: top balance due", "last request: 10 min ago"]


def test_absorption_status_ignores_what_another_boot_published(tmp_path):
    absorbing_node(tmp_path)
    files.write_json(str(tmp_path / "published.json"), {
        "fields": {"absorption_reason": "disabled"},
        "boot_id": "another-boot", "monotonic": 1.0, "loads": {}})
    lines = run_absorption(tmp_path, "status").stdout.splitlines()
    assert lines[-1].startswith("controller: nothing published in this boot")


def test_absorption_status_says_a_damaged_switch_reads_as_off(tmp_path):
    absorbing_node(tmp_path)
    pathlib.Path(paths(tmp_path)["switch_file"]).write_text("{")
    lines = run_absorption(tmp_path, "status").stdout.splitlines()
    assert lines[0] == ("absorption manager: off (the switch file cannot be "
                        "read, which reads as off)")


@pytest.mark.parametrize("text, why", [
    ('{"enabled": "no"}', 'holds enabled "no", not true or false'),
    ('{"enabled": 1}', "holds enabled 1, not true or false"),
    ('{"enabled": null}', "holds enabled null, not true or false"),
    ("{}", "holds no enabled key"),
])
def test_absorption_status_says_why_a_switch_reads_as_off(tmp_path, text,
                                                          why):
    absorbing_node(tmp_path)
    pathlib.Path(paths(tmp_path)["switch_file"]).write_text(text)
    lines = run_absorption(tmp_path, "status").stdout.splitlines()
    assert lines[0] == ("absorption manager: off (the switch file %s, which "
                        "reads as off)" % why)


def test_absorption_is_refused_on_a_node_without_the_block(tmp_path):
    absorbing_node(tmp_path, absorbing=False)
    result = run_absorption(tmp_path, "off")
    assert result.returncode == 2
    assert "no absorption block" in result.stderr
    assert not os.path.exists(paths(tmp_path)["switch_file"])


def test_the_command_line_and_the_loop_use_one_switch(tmp_path):
    """Off from the command line is the switch the loop reads, so the loop
    leaves no request after it."""
    absorbing_node(tmp_path)
    run_absorption(tmp_path, "off")
    world = World(tmp_path, soc=60.0, charger_hours=2.0, last_balance=DAY,
                  node=config.load(str(tmp_path / "node.yaml"),
                                   known_drivers=drivers.names()))
    world.machine().once()
    assert world.request() is None
    assert world.fields["absorption_reason"] == "disabled"

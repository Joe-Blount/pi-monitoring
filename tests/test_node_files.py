"""Checks on the node files that are actually deployed.

These are not about code coverage. They are about the class of mistake that a
unit test never sees: a node file that loads cleanly, lists cleanly, and then
fails on the machine because a driver needs a parameter nobody supplied.

Catching that here means it fails on a laptop in milliseconds rather than at a
site that takes a drive to reach.
"""

import datetime
import pathlib
import re

import pytest

from monitoring import config, drivers, lineproto, runner
from monitoring.control import files as control_files
from monitoring.control import spec as control_spec
from monitoring.drivers.base import Driver

REPO = pathlib.Path(__file__).resolve().parent.parent
NODE_FILES = sorted((REPO / "sites").glob("*/*.yaml"))
IDS = ["%s/%s" % (p.parent.name, p.name) for p in NODE_FILES]


def load(path):
    return config.load(path, drivers.names())


# -- the registry itself -----------------------------------------------------

@pytest.mark.parametrize("name", sorted(drivers.names()))
def test_every_registered_driver_can_be_imported(name):
    """A typo in the registry is otherwise found by the device never working."""
    cls = drivers.get(name)
    assert issubclass(cls, Driver)


@pytest.mark.parametrize("name", sorted(drivers.names()))
def test_every_driver_declares_a_mode_it_can_work_in(name):
    cls = drivers.get(name)
    assert cls.modes, name
    assert set(cls.modes) <= set(config.MODES), cls.modes


@pytest.mark.parametrize("name", sorted(drivers.names()))
def test_every_driver_describes_itself(name):
    """--list and --check print this while someone is standing at a machine."""
    assert drivers.get(name).description.strip()


# -- the deployed node files -------------------------------------------------

@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_every_declared_device_can_actually_be_constructed(path):
    """The gap between "the file parses" and "the device works".

    A driver raises for a parameter it cannot do without -- a serial port, a
    one-wire id -- when it is built, not when it is read. Without this, a node
    file missing one of those passes every other check and fails at the site.
    """
    node = load(path)
    for device in node.devices:
        # Keep state files out of the real /var/lib. Constructing a device
        # otherwise reads, and could create, the path a deployed machine uses.
        if "state_file" in device.params:
            device.params["state_file"] = None
        try:
            driver = runner.build_driver(device)
        except Exception as exc:
            pytest.fail("%s: device %r (%s) cannot be built: %s"
                        % (path.name, device.name, device.driver, exc))
        else:
            driver.close()





@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_no_two_devices_share_a_tag_set(path):
    """Two devices with identical tags write into one series. If they ever
    share a field name, one value silently overwrites the other, and nothing
    reports it."""
    seen = {}
    for device in node_devices(load(path)):
        key = tuple(sorted(device.tags.items()))
        assert key not in seen, (
            "%s: %r and %r carry identical tags %s. They would share a series."
            % (path.name, seen[key], device.name, dict(key)))
        seen[key] = device.name


def node_devices(node):
    return [d for d in node.devices if d.enabled]


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_measurement_and_site_names_are_safe_in_line_protocol(path):
    """A space or comma in a measurement name is legal but has to be escaped
    everywhere it appears, including in queries nobody thinks to escape."""
    node = load(path)
    assert re.match(r"^[A-Za-z0-9_]+$", node.measurement), node.measurement
    for device in node.devices:
        for key, value in device.tags.items():
            assert re.match(r"^[A-Za-z0-9_]+$", str(key)), key
            assert re.match(r"^[A-Za-z0-9_.:-]+$", str(value)), value


# -- what the drivers actually emit ------------------------------------------

#: A float as Python renders it, including the scientific notation it uses
#: for small and large magnitudes. A calibration scale of 0.00001 produces
#: 1e-05, which InfluxDB accepts and a digits-dot-digits pattern rejects, so
#: the one authoritative test would fail on correct output.
FIELD = re.compile(r'^[A-Za-z0-9_]+=(".*"|-?\d+\.\d+([eE][-+]?\d+)?|-?\d+[eE][-+]?\d+)$')


def split_unescaped(text, sep):
    """Split on `sep` where it is neither escaped nor inside a quoted string.

    A regex cannot do this: a field value may legitimately contain the
    separator, as an error message containing a space or a comma does.
    """
    parts, current, quoted, escaped = [], [], False, False
    for char in text:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        elif char == '"':
            quoted = not quoted
            current.append(char)
        elif char == sep and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def assert_valid_line(line):
    """Parse a line back, rather than matching substrings of it.

    Substring assertions pass on output that no database would accept. This
    checks the shape: measurement and tags, then fields, then a timestamp,
    with every numeric field a float and every string field quoted.
    """
    parts = split_unescaped(line, " ")
    assert len(parts) == 3, "expected measurement, fields and timestamp: %r" % line
    head, fields_part, timestamp = parts

    assert head, line
    assert timestamp.isdigit(), "no timestamp: %r" % line
    assert fields_part, "no fields: %r" % line

    for tag in split_unescaped(head, ",")[1:]:
        assert "=" in tag, "malformed tag %r in %r" % (tag, line)

    for field in split_unescaped(fields_part, ","):
        assert FIELD.match(field), (
            "field %r is neither a float nor a quoted string, so InfluxDB "
            "would take it as an integer or reject it: %r" % (field, line))


def test_the_validator_rejects_what_it_should():
    """A validator that accepts everything proves nothing about the lines it
    passes, so it is checked against known-bad output first."""
    with pytest.raises(AssertionError):
        assert_valid_line("m count=5 1700000000")        # integer, not a float
    with pytest.raises(AssertionError):
        assert_valid_line("m value=1.0")                 # no timestamp
    with pytest.raises(AssertionError):
        assert_valid_line("m 1700000000")                # no fields
    assert_valid_line("m,a=b value=1.0 1700000000")      # and accepts a good one
    assert_valid_line("m tiny=1e-05 1700000000")         # which InfluxDB accepts
    assert_valid_line("m big=1.5e+16 1700000000")


def test_every_driver_emits_lines_a_database_would_accept():
    """Every driver that can produce a reading without hardware, checked
    against the shape rather than against a substring."""
    from monitoring.drivers.ds18b20 import Ds18b20Driver
    from monitoring.drivers.dht import DhtDriver
    from monitoring.drivers.host import HostDriver
    from monitoring.drivers import vedirect
    from tests import vedirect_fixtures as fx

    fixtures = pathlib.Path(__file__).resolve().parent / "fixtures"
    cases = [
        ("host", HostDriver("host", {"sysfs_root": str(fixtures / "host"),
                                     "report_address": False}, {}).read()),
        ("ds18b20", Ds18b20Driver("t", {"bus_root": str(fixtures / "w1"),
                                        "device_id": "28-3ce1d44326bf"}, {}).read()),
        ("dht", DhtDriver("box", {"iio_root": str(fixtures / "iio"),
                                  "retries": 0}, {}).read()),
        ("vedirect", vedirect.normalize(dict(fx.SUNNY))),
        ("pi30", known_driver_fields()["pi30"]),
        ("rain_gauge", known_driver_fields()["rain_gauge"]),
    ]
    for name, values in cases:
        line = lineproto.line("site", {"location": "x", "node": "n"},
                              dict(values, ok=1.0), 1700000000000000000)
        assert_valid_line(line)


def test_a_tag_value_needing_escapes_survives_the_round_trip():
    """Nothing in the committed files needs this today, which is exactly why
    it is worth pinning before something does."""
    line = lineproto.line("m", {"place": "back shed, north"},
                          {"v": 1.0}, 1700000000000000000)
    assert_valid_line(line)
    # Not line.split(" "): the separator appears inside the value, which is
    # the whole point of escaping it.
    head = split_unescaped(line, " ")[0]
    assert "back\\ shed\\,\\ north" in head
    assert len(split_unescaped(head, ",")) == 2, "the escaped comma split a tag"


# -- field names the runner reserves -----------------------------------------

def known_driver_fields():
    """Field names the drivers can actually produce, from the fixtures."""
    from monitoring.drivers.ds18b20 import Ds18b20Driver
    from monitoring.drivers.dht import DhtDriver
    from monitoring.drivers.host import HostDriver
    from monitoring.drivers.rain_gauge import RainCounter
    from monitoring.drivers import abc_bms, eg4_modbus, jbd, open_meteo, pi30
    from monitoring.drivers import qinglan
    from tests import qinglan_fixtures as shunt_fx
    from monitoring.drivers import vedirect
    from tests import open_meteo_fixtures as forecast
    from tests import vedirect_fixtures as fx
    from tests import abc_bms_fixtures as bms
    from tests import eg4_modbus_fixtures as eg4
    from tests import jbd_fixtures as jbd_fx

    fixtures = pathlib.Path(__file__).resolve().parent / "fixtures"
    sunny = ("230.1 50.0 230.1 50.0 0800 0750 015 420 53.20 010 085 0045 "
             "02.7 103.5 53.10 00000 00010101 00 02 01230")
    return {
        "host": HostDriver("h", {"sysfs_root": str(fixtures / "host")}, {}).read(),
        "ds18b20": Ds18b20Driver("t", {"bus_root": str(fixtures / "w1"),
                                       "device_id": "28-3ce1d44326bf"}, {}).read(),
        "dht": DhtDriver("b", {"iio_root": str(fixtures / "iio"), "retries": 0},
                         {}).read(),
        # A frame's fields, and what the resident stream adds to them: the
        # charger's settings and the outcome of the last write request.
        "vedirect": dict(vedirect.normalize(dict(fx.SUNNY)), **{
            field: 0.0 for field in [setting[0] for setting in vedirect.SETTINGS]
            + list(vedirect.WRITE_FIELDS)}),
        "pi30": pi30.parse_qpigs(sunny),
        "rain_gauge": RainCounter(None, 0.011).fields(),
        "abc_bms": _abc_bms_fields(abc_bms, bms),
        # From the notifications a real pack sent, so a control block naming
        # a field it does not emit fails here. This is the pack the blind's
        # camera ladder reads its state of charge and its cell minimum from,
        # which makes it the one fixture those two references depend on.
        "jbd": jbd.parse(jbd_fx.real_messages()),
        # From frames a real shunt sent. The irrigation load reads its
        # current.
        "qinglan": qinglan.parse(shunt_fx.real_messages()),
        # From a register block captured off the inverter, so a
        # control block naming a field it does not emit fails here.
        "eg4_modbus": eg4_modbus.parse(eg4.PV_ON_RECHARGING),
        "open_meteo": open_meteo.OpenMeteoDriver("f", {
            "locate": lambda: forecast.PLACE,
            "fetch": lambda _url, _timeout: forecast.body(),
            "now": lambda zone: datetime.datetime(2026, 11, 6, tzinfo=zone)},
            {}).read_once(),
    }


def _abc_bms_fields(abc_bms, bms):
    """What a pack reading really contains, from generated frames."""
    messages = {}
    abc_bms.collect(messages, bms.status_frame())
    for frame in bms.cell_frames(bms.SIXTEEN_CELLS):
        abc_bms.collect(messages, frame)
    return abc_bms.parse(messages)


@pytest.mark.parametrize("driver_name", sorted(known_driver_fields()))
def test_no_driver_uses_a_field_name_the_runner_reserves(driver_name):
    """The same name carrying a float from one device and a string from
    another is a type conflict, and InfluxDB rejects the second. The point it
    would reject is the one whose entire job is to report a failure."""
    from monitoring.runner import RESERVED_FIELDS
    clash = set(known_driver_fields()[driver_name]) & set(RESERVED_FIELDS)
    assert not clash, (
        "%s emits %s, which the runner also writes. One of them would be "
        "rejected." % (driver_name, ", ".join(sorted(clash))))


def test_the_runner_renders_its_reserved_fields_with_one_type_each(tmp_path):
    """Across a reading, a failure and a disabled device."""
    from monitoring import runner as mod
    node = config.load(NODE_FILES[0], drivers.names())
    device = node.devices[0]

    rendered = {}
    for line in (mod.point(node, device, {"v": 1.0}, 1),
                 mod.failure_point(node, device, "a reason", 1),
                 mod.disabled_point(node, device, 1)):
        for field in split_unescaped(split_unescaped(line, " ")[1], ","):
            name, _, value = field.partition("=")
            kind = "string" if value.startswith('"') else "number"
            if name in mod.RESERVED_FIELDS:
                assert rendered.setdefault(name, kind) == kind, (
                    "%s is written as both a %s and a %s"
                    % (name, rendered[name], kind))


@pytest.mark.parametrize("nasty", ["two\nlines", "carriage\rreturn",
                                   "windows\r\nstyle"])
def test_a_line_break_in_a_value_cannot_split_a_point(nasty):
    """A newline ends a point. One exception message containing one would
    leave an unterminated quote, and telegraf fails the whole batch on a
    malformed line, costing every device its reading for that interval."""
    line = lineproto.line("m", {"device": "d"},
                          {"ok": 0.0, "error_message": nasty}, 1700000000)
    assert len(line.splitlines()) == 1
    assert_valid_line(line)


def test_a_line_break_in_a_tag_value_cannot_split_a_point():
    line = lineproto.line("m", {"device": "two\nlines"}, {"v": 1.0}, 1700000000)
    assert len(line.splitlines()) == 1


@pytest.mark.parametrize("site", sorted({p.parent.name for p in NODE_FILES}))
def test_each_node_of_a_site_is_tagged_distinctly(site):
    """Two machines at one site write the same measurement. Only the node tag
    separates them, so a node file copied to make a third machine with that
    line forgotten puts two Pis into one series, overwriting each other with
    no error anywhere."""
    seen = {}
    for path in sorted((REPO / "sites" / site).glob("*.yaml")):
        node = load(path)
        tag = node.tags.get("node")
        assert tag, "%s sets no node tag" % path.name
        assert tag not in seen, (
            "%s and %s both tag themselves %r; they would share every series"
            % (seen[tag], path.name, tag))
        seen[tag] = path.name


#: How many loads of each type the deployed node files are expected to
#: declare. Spelled out so that losing one is a failure rather than a quietly
#: smaller test run. Update it deliberately when a load is added or removed.
#: Counts include the example site, which documents every option and so
#: declares one of most things.
EXPECTED_LOADS = {"battery_heating": 2, "vent_fan": 1,
                  "dc_branch": 4, "sequenced_ac": 2, "cpu_fan": 5}


def loads_of_type(kind):
    """Every load of one type across the deployed node files.

    Asserts it found as many as expected. A collector that silently returns
    nothing makes every test built on it pass by having nothing to check,
    which is how a typo in a load type survived review.
    """
    found = []
    for path in NODE_FILES:
        node = load(path)
        for name, spec in (node.control.get("loads") or {}).items():
            if spec.get("type") == kind:
                found.append(("%s/%s" % (path.parent.name, name), spec))
    assert len(found) == EXPECTED_LOADS[kind], (
        "expected %d %s load(s) across the node files, found %d"
        % (EXPECTED_LOADS[kind], kind, len(found)))
    return found


def test_every_expected_load_is_present():
    """The one test that fails when a load is renamed, removed or retyped."""
    for kind in EXPECTED_LOADS:
        assert loads_of_type(kind)


def battery_heating_loads():
    return loads_of_type("battery_heating")


def test_battery_heating_fails_off():
    """A dead Pi leaving cameras on costs a flat battery, which the BMS
    bounds. A dead Pi leaving a heater on against a battery has no bound."""
    for label, spec in battery_heating_loads():
        assert spec.get("polarity") == "energize_to_connect", label


def test_battery_heating_declares_what_to_do_without_a_temperature():
    """Either answer is defensible and they need different hardware, so the
    file must say which. Falling back reproduces a plain thermostatic heater,
    which is safe only because a mechanical cutout sits in series; refusing
    costs a winter of charging whenever the radio is unreliable."""
    for label, spec in battery_heating_loads():
        choice = spec.get("on_stale_data")
        assert choice in ("fallback", "deny"), "%s: %r" % (label, choice)
        if choice == "fallback":
            # Present, which may be an empty list. Empty is a real answer: it
            # means degrade straight to heating on production alone, which is
            # what the dumb heater this replaces already does. What must not
            # happen is the key being absent, because then nobody decided.
            assert "fallback_sources" in (spec.get("temperature") or {}), label


def test_battery_heating_has_a_hard_upper_limit():
    """The working thresholds aim at a target. This one is the stop that does
    not care what the target was."""
    for label, spec in battery_heating_loads():
        assert (spec.get("stop_if_any") or {}).get("any_sensor_above_f"), label


def test_battery_heating_thresholds_are_not_inverted():
    """Stop warmer than start, or the load either never runs or never stops.
    The gap is the deadband, and the thermal loop is slow enough to need a
    wide one."""
    for label, spec in battery_heating_loads():
        start = (spec.get("heat_if_all") or {})["coldest_below_f"]
        stop = (spec.get("stop_if_any") or {})["coldest_above_f"]
        assert stop > start, "%s: stops at %s, starts at %s" % (label, stop, start)
        assert stop - start >= 5.0, "%s: deadband is only %s F" % (label, stop - start)


def test_battery_heating_reads_more_than_one_temperature():
    """The coldest sensor governs, which needs more than one to mean anything.
    These packs report about two sensors each."""
    for label, spec in battery_heating_loads():
        sources = (spec.get("temperature") or {}).get("sources") or []
        assert len(sources) >= 2, "%s: %d source(s)" % (label, len(sources))


def test_battery_heating_waits_on_production_not_on_charge_current():
    """A pack too cold to charge accepts nothing, so charge current is zero
    exactly when heating is needed. Gating on it would make the condition
    unsatisfiable. Production is measured before the battery has a say."""
    for label, spec in battery_heating_loads():
        source = ((spec.get("require_production") or {}).get("source") or {})
        field = source.get("field", "")
        assert "amps" not in field and "current" not in field, "%s: %s" % (label, field)
        assert field, label


def vent_fan_loads():
    return loads_of_type("vent_fan")


def test_a_vent_fan_fails_off():
    """A fan is indifferent to power cycling, so the reason the camera branch
    is normally closed does not apply. Left stuck on it costs half an amp
    through winter nights, taken from the bank in the season it can least
    afford."""
    for label, spec in vent_fan_loads():
        assert spec.get("polarity") == "energize_to_connect", label


def test_a_vent_fan_compares_two_different_sensors():
    """Inside and outside pointed at one sensor gives a differential that is
    always zero, so the fan never runs and nothing reports an error."""
    for label, spec in vent_fan_loads():
        inside, outside = spec["inside"], spec["outside"]
        assert inside["device"] != outside["device"], label


def test_a_vent_fan_has_hysteresis_on_both_conditions():
    """Either condition without a deadband chatters around its threshold, and
    a fan switching every loop is both useless and loud."""
    for label, spec in vent_fan_loads():
        run, stop = spec["run_if_all"], spec["stop_if_any"]
        assert stop["inside_below_f"] < run["inside_above_f"], label
        assert (stop["outside_cooler_by_less_than_f"]
                < run["outside_cooler_by_f"]), label


def test_a_vent_fan_only_runs_when_outside_is_cooler():
    """Moving air warmer than the air it replaces heats the building and spends
    power to do it. This is the condition a timer cannot express, and running
    all summer gets it wrong on every humid night."""
    for label, spec in vent_fan_loads():
        assert spec["run_if_all"]["outside_cooler_by_f"] > 0, label


# -- control references must resolve ----------------------------------------

def control_references(node):
    """Every {device, field} pair a control block names, with its location.

    Control blocks are a specification for a controller that is not written
    yet, so nothing executes them and a wrong name produces no error. The
    consequence arrives later as a load that never runs, and the one state the
    specification says to handle silently is a reading that is never fresh.
    """
    found = []
    for load_name, load in (node.control.get("loads") or {}).items():
        def walk(value, path):
            if isinstance(value, dict):
                if "device" in value and "field" in value:
                    found.append(("%s.%s" % (load_name, path), value))
                    return
                for key, inner in value.items():
                    walk(inner, "%s.%s" % (path, key) if path else key)
            elif isinstance(value, list):
                for index, inner in enumerate(value):
                    walk(inner, "%s[%d]" % (path, index))
        walk(load, "")
    return found


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_control_names_a_device_the_node_actually_declares(path):
    """A load reading a device that lives on another machine breaks the rule
    that a decision never depends on the network, and it cannot work."""
    node = load(path)
    declared = {d.name for d in node.devices}
    for where, ref in control_references(node):
        assert ref["device"] in declared, (
            "%s: %s names device %r, which this node does not declare. "
            "It has: %s" % (path.name, where, ref["device"],
                            ", ".join(sorted(declared)) or "none"))


#: Drivers with no implementation yet, so there is nothing to check a field
#: name against. Listed rather than inferred, because "no fixture" used to
#: mean "skip", and skipping is how a reference goes unchecked forever.
DRIVERS_WITHOUT_FIELDS = {"ble_bms", "ble_shunt"}

#: References to fields a driver is expected to emit but does not yet. Each
#: one is a deliberate forward reference, and listing it here is what keeps
#: the test honest: everything not on this list must resolve today.
#:
#: These two wait on finding the temperature offsets in the ABC-BMS reply,
#: which needs a --raw capture next to a pack. The load that uses them is
#: disabled until then.
PENDING_REFERENCES = {("abc_bms", "temp_1"), ("abc_bms", "temp_2")}


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_control_names_a_field_its_driver_really_emits(path):
    """The failure this exists for: a threshold on a field no driver produces.
    The reading is never fresh, the load never runs, and nothing reports it,
    because an absent reading is a state the specification handles quietly."""
    node = load(path)
    fields = known_driver_fields()
    for where, ref in control_references(node):
        device = node.find(ref["device"])
        if device is None:
            continue                      # the test above reports this
        if device.driver in DRIVERS_WITHOUT_FIELDS:
            continue
        if (device.driver, ref["field"]) in PENDING_REFERENCES:
            continue

        emitted = fields.get(device.driver)
        assert emitted is not None, (
            "%s: %s names the %s driver, which has no fixture here, so its "
            "field names are unchecked. Add one to known_driver_fields, or "
            "list the driver in DRIVERS_WITHOUT_FIELDS if it is a stub."
            % (path.name, where, device.driver))
        assert ref["field"] in emitted, (
            "%s: %s wants %r from the %s driver, which emits: %s"
            % (path.name, where, ref["field"], device.driver,
               ", ".join(sorted(emitted))))


def test_every_pending_reference_is_still_pending():
    """Stops the exemption list from rotting. Once a driver does emit one of
    these, the entry has to go, or it would hide the next mistake in the same
    field name."""
    fields = known_driver_fields()
    for driver_name, field in sorted(PENDING_REFERENCES):
        emitted = fields.get(driver_name)
        if emitted is None:
            continue
        assert field not in emitted, (
            "the %s driver now emits %r, so remove it from "
            "PENDING_REFERENCES" % (driver_name, field))


def test_the_reference_walker_finds_nested_and_listed_references():
    """The walker is the test's own machinery. If it silently found nothing,
    both tests above would pass by checking nothing, which is the failure
    mode they exist to prevent."""
    spec = {"type": "vent_fan",
            "inside": {"device": "box", "field": "temp"},
            "temperature": {"sources": [{"device": "p1", "field": "a"},
                                        {"device": "p2", "field": "b"}]}}

    class FakeNode:
        control = {"loads": {"l": spec}}

    found = dict(control_references(FakeNode()))
    assert len(found) == 3
    assert found["l.inside"]["device"] == "box"
    assert any(k.endswith("[1]") for k in found)


# -- the shipped control block ----------------------------------------------

def enabled_everywhere(path):
    """A node's control block read as though every device it declares were
    enabled.

    The blind's downstairs machine is not installed, and its battery
    devices are declared disabled there while the upstairs node polls them.
    The spec refuses a ladder whose source nothing will write, so the block
    cannot be validated as the file stands. That refusal is correct and is
    asserted below; this is how the ladder's shape and thresholds are checked
    without pretending the file is deployable today.
    """
    node = load(path)
    for device in node.devices:
        device.enabled = True
    return control_spec.load_control(node)


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_every_control_block_has_keys_the_loop_still_reads(path):
    """The block-level keys, for every file in the repository.

    The other tests here reach into one named file, and the example and the
    downstairs node specify a load type this controller does not drive, so
    they cannot be validated whole. Their own keys can be, and that is
    where the quiet failure lives: the validator is otherwise reached only
    when a controller starts, a controller starts only where control is
    enabled, so a key the validator refuses can sit in a file with control
    off until the day somebody turns it on, an hour from the nearest road.
    """
    node = load(path)
    if not node.control:
        pytest.skip("no control block")
    control_spec.check_control_keys(node.control)


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_a_node_that_controls_loads_also_reports_what_it_decided(path):
    """A controller nobody can see is worse than no controller.

    The decisions, the shed level, the reason code and the controller's own
    age are the only evidence that load shedding is working, and the one
    thing most worth knowing is that the controller has stopped: every load
    is then sitting at its fail-safe and nothing is managing the battery. The
    loop reaches the database through a device declared like any other, so a
    control block with no such device publishes nothing at all.
    """
    node = load(path)
    if not node.control:
        pytest.skip("no control block")
    control = [d for d in node.devices if d.driver == "control"]
    assert len(control) == 1, (
        "a node with a control block needs exactly one device reading the "
        "controller's published document")


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_the_control_device_reads_the_file_the_loop_writes(path):
    """Two files name this path and they have to agree.

    The driver takes the path from the node file rather than importing it,
    because a driver here may import the driver base and nothing else, so
    that any of them can be lifted out by moving one file. That boundary is
    worth keeping and this is what pays for it: a node file pointing
    anywhere else gives a collector that reports a stopped controller for
    ever while the controller runs perfectly.
    """
    node = load(path)
    if not node.control:
        pytest.skip("no control block")
    for device in node.devices:
        if device.driver == "control":
            assert device.params.get("path") == control_files.PUBLISHED


@pytest.mark.parametrize("path", NODE_FILES, ids=IDS)
def test_the_control_device_and_the_controller_are_switched_together(path):
    """Each half alone is a reporting fault in one direction.

    The device enabled with the controller off is a poll that fails every
    interval saying the controller has published nothing, which is true and
    is noise. The controller on with the device disabled is a shed nobody can
    see, and a controller that has died looks exactly like one with nothing
    to do.
    """
    node = load(path)
    if not node.control:
        pytest.skip("no control block")
    wanted = bool(node.control.get("enabled"))
    for device in node.devices:
        if device.driver == "control":
            assert device.enabled is wanted, (
                "control is %s and its reporting device is %s"
                % ("enabled" if wanted else "disabled",
                   "enabled" if device.enabled else "disabled"))


def test_the_shipped_camera_ladder_is_the_one_that_was_agreed():
    """The numbers, not the shape. A typo in a threshold here is a load
    behaving differently from what anybody decided, on a machine an hour
    away, and nothing else in the suite reads this file's control block."""
    loads = enabled_everywhere(REPO / "sites" / "blind1" / "downstairs.yaml")
    assert sorted(loads) == ["cameras_far", "cameras_near", "cpu_fan",
                             "nvr"], (
        "irrigation must stay declared and undriven")

    cameras = loads["cameras_near"]
    assert cameras["control_pin"] == 27
    assert cameras["polarity"] == "energize_to_shed", (
        "de-energized must connect the cameras, so a dead Pi leaves the site "
        "watched and a reboot does not power cycle the recorder")
    assert cameras["min_run"] == 600.0
    assert cameras["min_off"] == 1800.0

    ladder = cameras["shed_ladder"]
    assert ladder["source"] == {"device": "bms",
                                "field": "state_of_charge_pct"}
    assert ladder["stale_after"] == 600.0
    assert ladder["release_margin_pct"] == 15.0
    assert ladder["enter_after_readings"] == 2
    assert ladder["restore_dwell"] == 900.0

    assert [tier["below_pct"] for tier in ladder["tiers"]] == [50.0, 25.0, 10.0]
    assert ladder["tiers"][0]["schedule"] == {
        "type": "clock", "on_from": 5 * 60, "on_to": 22 * 60}
    assert ladder["tiers"][2]["schedule"] == {"type": "never"}

    import datetime as _dt
    windows = ladder["tiers"][1]["schedule"]["on_windows"]
    assert windows == [
        {"from": ("sunrise", _dt.timedelta(hours=-1)),
         "to": ("sunrise", _dt.timedelta(hours=2))},
        {"from": ("sunset", _dt.timedelta(hours=-2)),
         "to": ("sunset", _dt.timedelta(hours=1))},
    ], "the deer movement windows"

    floor = ladder["floor"]["sources"]
    assert [(f["device"], f["field"], f["fallback"]) for f in floor] == [
        ("bms", "cell_min_volts", False),
        ("shunt", "shunt_volts", True),
        ("mppt", "battery_volts", True)], (
        "the cell minimum is the real floor, and the pack voltages stand in "
        "only while the battery radio is quiet")
    assert (floor[0]["shed_below"], floor[0]["restore_above"]) == (3.15, 3.25)
    for pack in floor[1:]:
        assert (pack["shed_below"], pack["restore_above"]) == (12.6, 13.0)


BLIND_NODES = [REPO / "sites" / "blind1" / name
               for name in ("upstairs.yaml", "downstairs.yaml")]


@pytest.mark.parametrize("path", BLIND_NODES, ids=lambda path: path.stem)
def test_each_blind_pi_has_the_cpu_fan_that_was_agreed(path):
    """The same block on both machines, so the two box builds are wired
    alike: one relay channel on GPIO24, on at 165 F and off at 145 F."""
    fan = enabled_everywhere(path)["cpu_fan"]
    assert fan["control_pin"] == 24
    assert fan["source"] == {"device": "host", "field": "cpu_temp_f"}
    assert (fan["run_above_f"], fan["stop_below_f"]) == (165.0, 145.0)
    assert fan["stale_after"] == 120.0


def test_a_cpu_fan_fails_off():
    """A dead Pi needs no cooling."""
    for label, spec in loads_of_type("cpu_fan"):
        assert spec.get("polarity") == "energize_to_connect", label


def test_the_upstairs_control_block_is_accepted_as_it_stands():
    """Nothing forced. Both fans read devices the node polls, so the block can
    run once control is switched on."""
    loads = control_spec.load_control(
        load(REPO / "sites" / "blind1" / "upstairs.yaml"))
    assert sorted(loads) == ["cpu_fan", "vent_fan"]


def garage_heating(**control):
    """The garage node with its one load switched on, as far as the file can
    be without being edited. `control` is what the file cannot yet say."""
    node = load(REPO / "sites" / "garage" / "garage.yaml")
    node.control["loads"]["battery_heating"]["enabled"] = True
    node.control.update(control)
    return node


def test_the_garage_control_block_drives_the_heater_alone():
    """The fan has no relay connected, so the heater is the one load."""
    node = load(REPO / "sites" / "garage" / "garage.yaml")
    assert sorted(control_spec.load_control(node)) == ["battery_heating"]
    assert node.control["relay_trigger"] == "low"


def test_the_garage_loads_sit_on_their_own_channels_of_the_block():
    """Channel 1 to 4 are GPIO 17, 18, 27 and 22, the same pins the eight
    channel nodes use for their first four. The router is on channel 1 and the
    heater on channel 4. Pins with no load here are held."""
    node = load(REPO / "sites" / "garage" / "garage.yaml")
    loads = node.control["loads"]
    assert loads["cpu_fan"]["control_pin"] == 18
    assert loads["battery_heating"]["control_pin"] == 22
    assert node.control["spare_pins"] == [17, 27]


def test_the_garage_box_sensor_shares_the_other_nodes_pin():
    node = load(REPO / "sites" / "garage" / "garage.yaml")
    box = node.find("box")
    assert box.driver == "dht"
    assert box.enabled is True
    assert box.params["pin"] == 3


def test_the_garage_fan_and_heater_parse_once_enabled_with_their_devices():
    node = garage_heating()
    node.control["loads"]["cpu_fan"]["enabled"] = True
    for device in node.devices:
        device.enabled = True
    loads = control_spec.load_control(node)
    assert sorted(loads) == ["battery_heating", "cpu_fan"]


def test_the_garage_heating_block_parses_once_enabled_with_its_devices():
    """The trigger here stands in for the board's, which nothing knows yet."""
    node = garage_heating(relay_trigger="high")
    for device in node.devices:
        device.enabled = True
    heater = control_spec.load_control(node)["battery_heating"]

    assert heater["control_pin"] == 22
    assert heater["polarity"] == "energize_to_connect"
    assert heater["on_stale_data"] == "fallback"
    assert sorted((s["device"], s["field"]) for s in heater["sources"]) == [
        ("pack1", "temp_1"), ("pack1", "temp_2"),
        ("pack2", "temp_1"), ("pack2", "temp_2")]
    assert (heater["coldest_below_f"], heater["coldest_above_f"],
            heater["any_sensor_above_f"]) == (41.0, 50.0, 70.0)
    assert heater["production"]["source"] == {"device": "inverter",
                                              "field": "pv_volts"}
    assert heater["production"]["above_volts"] == 80.0
    assert (heater["max_run_per_day"], heater["cooldown"]) == (21600.0, 900.0)

    floor = heater["charge_floor"]
    assert [s["device"] for s in floor["sources"]] == ["pack1", "pack2"]
    assert floor["below_pct"] == 50.0

    preheat = heater["preheat"]
    assert preheat["lead"].total_seconds() == 7200.0
    assert [s["device"] for s in preheat["soc_sources"]] == ["pack1", "pack2"]
    assert preheat["soc_above_pct"] == 40.0
    assert preheat["forecast_source"] == {"device": "forecast",
                                          "field": "shortwave_wm2"}
    assert preheat["forecast_above_wm2"] == 150.0
    assert preheat["forecast_stale_after"] == 64800.0


def test_the_garage_heating_block_is_refused_without_a_relay_trigger():
    node = garage_heating()
    del node.control["relay_trigger"]
    for device in node.devices:
        device.enabled = True
    with pytest.raises(control_spec.SpecError, match="relay_trigger"):
        control_spec.load_control(node)


def test_the_garage_heating_block_is_refused_while_the_forecast_is_disabled():
    """Enabling the load alone says which device is off rather than running a
    preheat that could never pass its gate."""
    node = load(REPO / "sites" / "garage" / "garage.yaml")
    node.find("forecast").enabled = False
    with pytest.raises(control_spec.SpecError) as raised:
        control_spec.load_control(node)
    assert "forecast" in str(raised.value)


def test_the_garage_forecast_device_is_declared_and_enabled():
    node = load(REPO / "sites" / "garage" / "garage.yaml")
    forecast = node.find("forecast")
    assert forecast.driver == "open_meteo"
    assert forecast.enabled is True


def test_the_example_heating_block_parses_once_enabled_with_its_devices():
    """The example documents every option, so it has to be a block the
    controller would accept."""
    node = load(REPO / "sites" / "example" / "node.yaml")
    for device in node.devices:
        device.enabled = True
    raw = node.control["loads"]["battery_heating"]
    heater = control_spec.load_spec(
        "battery_heating", dict(raw, enabled=True),
        {device.name for device in node.devices})
    assert heater["preheat"]["forecast_above_wm2"] == 150.0


def test_no_node_file_carries_a_position_for_the_forecast():
    """Building the driver refuses one, but that only happens on the machine."""
    for path in NODE_FILES:
        for device in load(path).devices:
            assert not {"latitude", "longitude"} & set(device.params), path


#: What the far cameras and the recorder were agreed to do, beside the near
#: cameras' ladder above: the pin, and each tier's threshold and schedule
#: type. The far cameras keep the near ones' windows at higher thresholds.
OTHER_CAMERA_BRANCHES = {
    "cameras_far": (23, [(60.0, "clock"), (40.0, "solar"), (20.0, "never")],
                    (600.0, 1800.0)),
    "nvr": (10, [(5.0, "never")], (600.0, 1800.0)),
}


@pytest.mark.parametrize("name", sorted(OTHER_CAMERA_BRANCHES))
def test_the_other_camera_branches_are_the_ones_that_were_agreed(name):
    loads = enabled_everywhere(REPO / "sites" / "blind1" / "downstairs.yaml")
    near, branch = loads["cameras_near"], loads[name]
    pin, tiers, timers = OTHER_CAMERA_BRANCHES[name]

    assert branch["control_pin"] == pin
    assert branch["polarity"] == "energize_to_shed", (
        "a dead Pi must leave every camera branch running")
    assert (branch["min_run"], branch["min_off"]) == timers

    ladder = branch["shed_ladder"]
    assert [(tier["below_pct"], tier["schedule"]["type"])
            for tier in ladder["tiers"]] == tiers
    for key in ("source", "stale_after", "release_margin_pct",
                "enter_after_readings", "restore_dwell", "floor"):
        assert ladder[key] == near["shed_ladder"][key], key
    if name != "cameras_far":
        return
    # Each window is the near cameras' one, opening five minutes later.
    later = datetime.timedelta(minutes=5)
    for mine, theirs in zip(ladder["tiers"], near["shed_ladder"]["tiers"]):
        kind = mine["schedule"]["type"]
        if kind == "clock":
            assert mine["schedule"] == dict(
                theirs["schedule"], on_from=theirs["schedule"]["on_from"] + 5)
        elif kind == "solar":
            shifted = [dict(w, **{"from": (w["from"][0], w["from"][1] + later)})
                       for w in theirs["schedule"]["on_windows"]]
            assert mine["schedule"]["on_windows"] == shifted


def test_the_camera_windows_stay_inside_the_tier_above_them_all_year():
    """A deeper tier must only ever remove running time.

    Intersection semantics make that true however these are edited, so this
    is not load bearing for correctness. It is here because the margin is
    minutes: measured against an almanac the dawn window opens nine minutes
    after the tier above permits it and the dusk window closes seven minutes
    before it stops. An edit widening either one by a quarter of an hour
    would start clipping, and this says so before somebody wonders why.
    """
    import zoneinfo

    from monitoring.control import sun

    loads = enabled_everywhere(REPO / "sites" / "blind1" / "downstairs.yaml")
    tiers = loads["cameras_near"]["shed_ladder"]["tiers"]
    clock_tier = tiers[0]["schedule"]
    windows = tiers[1]["schedule"]["on_windows"]

    zone = zoneinfo.ZoneInfo("America/Chicago")
    worst = None
    for day in range(1, 366):
        date = datetime.date(2026, 1, 1) + datetime.timedelta(days=day - 1)
        rise, _, set_ = sun.events(date, 37.0, -97.4, zone)
        events = {"sunrise": rise, "sunset": set_}
        for window in windows:
            for edge in ("from", "to"):
                event, offset = window[edge]
                when = events[event] + offset
                minute = when.hour * 60 + when.minute
                room = min(minute - clock_tier["on_from"],
                           clock_tier["on_to"] - minute)
                if worst is None or room < worst[0]:
                    worst = (room, date, edge, when.time())

    assert worst[0] >= 0, (
        "on %s the %s edge falls at %s, outside the period the tier above "
        "permits, so the deeper tier would ask for power the shallower one "
        "refuses" % (worst[1], worst[2], worst[3]))


def test_each_bluetooth_device_at_a_site_has_one_reader():
    """The packs and the shunt allow one connection at a time, so two nodes
    polling one address would take turns failing."""
    readers = {}
    for path in sorted((REPO / "sites" / "blind1").glob("*.yaml")):
        node = load(path)
        for device in node.devices:
            address = (device.params or {}).get("address")
            if device.enabled and address:
                readers.setdefault(address, []).append(path.stem)
    assert readers
    assert all(len(nodes) == 1 for nodes in readers.values()), readers


def test_the_downstairs_control_block_has_every_source_it_reads():
    node = load(REPO / "sites" / "blind1" / "downstairs.yaml")
    control_spec.load_control(node)


#: The Pi header's physical pin for each GPIO the downstairs harness uses.
HEADER = {17: 11, 18: 12, 27: 13, 22: 15, 23: 16, 24: 18, 10: 19, 25: 22,
          9: 21}

#: GPIOs the Pi pulls low at boot. Every relay pin on one board shares one
#: resting state, so a single watched boot shows how the board takes it on
#: every channel. The serial console drives 14 and 15.
PULLED_LOW_AT_BOOT = set(range(9, 28)) - {14, 15}


def downstairs_relay_pins(node):
    pins = []
    for load in node.control["loads"].values():
        pins.append(load.get("control_pin"))
        for part in ("inverter", "pump"):
            if isinstance(load.get(part), dict):
                pins.append(load[part]["control_pin"])
    return [pin for pin in pins if pin is not None]


def test_the_downstairs_relay_harness_is_one_connector_on_physical_11_to_22():
    """Every relay channel shares one 2x6 connector, so a replacement Pi
    takes the relay harness as one plug. A pin outside the block is a loose
    wire somebody has to find again in three years."""
    node = load(REPO / "sites" / "blind1" / "downstairs.yaml")
    relays = downstairs_relay_pins(node) + node.control["spare_pins"]
    assert len(relays) == 8, "one per channel of the relay board"
    assert len(set(relays)) == 8
    for pin in relays:
        assert pin in HEADER, "GPIO%d is outside physical 11 to 22" % pin
        assert 11 <= HEADER[pin] <= 22


def test_the_downstairs_sensor_plug_sits_at_the_end_of_the_header():
    """The sensor's plug takes physical 1, 5 and 6, butted against the end
    of the header so it cannot go on one pin off. Its data pin is GPIO3,
    which carries the board's own pull-up."""
    node = load(REPO / "sites" / "blind1" / "downstairs.yaml")
    sensor = [d for d in node.devices if d.driver == "dht"]
    assert [d.params["pin"] for d in sensor] == [3]


def test_every_downstairs_relay_pin_rests_the_same_way_at_boot():
    node = load(REPO / "sites" / "blind1" / "downstairs.yaml")
    for pin in downstairs_relay_pins(node) + node.control["spare_pins"]:
        assert pin in PULLED_LOW_AT_BOOT, (
            "GPIO%d does not rest like the other relay pins at boot, so the "
            "boot watched on them says nothing about it" % pin)


def test_the_downstairs_spare_channels_are_held():
    node = load(REPO / "sites" / "blind1" / "downstairs.yaml")
    assert node.control["spare_pins"] == [17, 18]


def test_the_garage_bench_file_drives_only_the_fan_on_the_garage_pin():
    """The bench shares the garage's pin plan, and leaves the heat tape and
    the spare channels undeclared so a probe can drive them."""
    node = load(REPO / "sites" / "garage" / "bench.yaml")
    loads = control_spec.load_control(node)
    assert sorted(loads) == ["cpu_fan"]
    assert loads["cpu_fan"]["control_pin"] == 17
    assert node.control["relay_trigger"] == "low"
    assert "spare_pins" not in node.control
    assert node.find("box").params["pin"] == 3
    garage = load(REPO / "sites" / "garage" / "garage.yaml")
    assert node.measurement != garage.measurement

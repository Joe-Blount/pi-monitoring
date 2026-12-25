"""The committed energy dashboard is what its builder makes from the query.

The dashboard's daily cells are the daily energy query with a different
start. A dashboard edited by hand, or a query changed without rebuilding,
would show figures the documented query does not compute.
"""

import json
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
BUILD = REPO / "docs" / "dashboards" / "build.py"
DASHBOARD = REPO / "docs" / "dashboards" / "blind1-energy.json"
HEALTH = REPO / "docs" / "dashboards" / "pi-health.json"
CHINS = REPO / "docs" / "dashboards" / "blind1-chins.json"
VICTRON = REPO / "docs" / "dashboards" / "blind1-victron.json"
SOK = REPO / "docs" / "dashboards" / "garage-sok.json"
INVERTER = REPO / "docs" / "dashboards" / "garage-charge-inverter.json"
GENERATOR = REPO / "docs" / "dashboards" / "blind1-generator.json"
BUILT = [DASHBOARD, HEALTH, CHINS, VICTRON, SOK, INVERTER, GENERATOR]


def _template(path=DASHBOARD):
    return json.loads(path.read_text())


def test_the_committed_dashboard_matches_its_builder():
    result = subprocess.run([sys.executable, str(BUILD), "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _charts(path=DASHBOARD):
    (dashboard,) = _template(path)
    return dashboard["spec"]["charts"]


@pytest.mark.parametrize("path", BUILT)
def test_the_dashboard_is_a_template_in_the_format_the_cloud_export_writes(path):
    (dashboard,) = _template(path)
    assert dashboard["apiVersion"] == "influxdata.com/v2alpha1"
    assert dashboard["kind"] == "Dashboard"
    for chart in dashboard["spec"]["charts"]:
        if chart["kind"] == "Markdown":
            assert chart["note"].strip()
            continue
        assert chart["kind"] in {"Xy", "Single_Stat", "Table"}
        assert chart["queries"][0]["query"].strip()


def test_the_daily_cells_follow_the_dashboards_time_range():
    daily = [c for c in _charts() if c["name"].startswith("Daily energy")]
    assert len(daily) == 3
    for chart in daily:
        text = chart["queries"][0]["query"]
        assert "v.timeRangeStart" in text
        assert "lookback" not in text


@pytest.mark.parametrize("path", BUILT)
def test_the_cells_tile_the_grid_without_overlapping(path):
    taken = set()
    for chart in _charts(path):
        x, y, w, h = chart["xPos"], chart["yPos"], chart["width"], chart["height"]
        assert 0 <= x and x + w <= 12
        for column in range(x, x + w):
            for row in range(y, y + h):
                assert (column, row) not in taken
                taken.add((column, row))


def test_the_health_dashboard_names_no_machine():
    """A machine added later must appear with no edit to the dashboard."""
    files = [p for p in (REPO / "sites").glob("*/*.yaml")
             if p.parent.name != "example"]
    names = {p.stem for p in files} | {p.parent.name for p in files}
    for chart in _charts(HEALTH):
        text = chart["queries"][0]["query"]
        for name in names:
            assert '"%s"' % name not in text, (chart["name"], name)


def test_the_health_dashboard_reads_only_fields_the_host_device_publishes():
    """A renamed host field would otherwise blank a column with no error."""
    import importlib.util
    from tests.test_node_files import known_driver_fields
    spec = importlib.util.spec_from_file_location("build", BUILD)
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    published = set(known_driver_fields()["host"])
    derived = {"site", "node", "seen", "up"}
    columns = {field for field, _ in build.MACHINE_COLUMNS} - derived
    assert columns <= published
    graphed = {chart["queries"][0]["query"].split('r._field == "')[1].split('"')[0]
               for chart in _charts(HEALTH) if chart["kind"] == "Xy"}
    assert graphed <= published


def _assert_reads_only(path, published, extra=None):
    """Every field a dashboard names is one its device publishes. `extra`
    gives a cell that also reads another device the fields that device
    publishes."""
    import re
    for chart in _charts(path):
        if chart["kind"] == "Markdown":
            continue
        text = chart["queries"][0]["query"]
        named = set(re.findall(r'r\._field == "([a-z0-9_]+)"', text))
        allowed = published | (extra or {}).get(chart["name"], set())
        assert named <= allowed, (chart["name"], named - allowed)
        for pattern in re.findall(r"r\._field =~ /([^/]+)/", text) + re.findall(
                r"fields: /([^/]+)/", text):
            alternation = re.fullmatch(r"\^\(([a-z0-9_|\[\]+-]+)\)\$", pattern)
            if alternation:
                for part in alternation.group(1).split("|"):
                    assert any(re.fullmatch(part, field) for field in published), (
                        chart["name"], part)
            else:
                assert any(re.search(pattern, field) for field in published), (
                    chart["name"], pattern)


#: The Chins cells that read the downstairs controller's top balance fields.
CHINS_BALANCE_CELLS = (
    "Last top balance", "Push ends", "Top balance", "Days since top balance",
    "Highest cell (target 3.50 V)", "Cell spread (target under 10 mV)",
    "Hold left (of 2 h)", "Top balance hold", "Push to top balance")


def test_the_chins_dashboard_reads_only_fields_the_pack_publishes():
    """A renamed pack field would otherwise blank a cell with no error. The
    top balance cells read the controller, and only fields it publishes."""
    from monitoring.control import balance
    from tests.test_node_files import known_driver_fields
    fields = known_driver_fields()
    extra = {name: set(balance.PUBLISHED_FIELDS)
             for name in CHINS_BALANCE_CELLS}
    extra["Current by pack (positive is charging)"] = set(fields["qinglan"])
    _assert_reads_only(CHINS, set(fields["jbd"]), extra=extra)


def test_the_chins_top_balance_cells_read_the_controller():
    charts = {chart["name"]: chart for chart in _charts(CHINS)}
    for name in CHINS_BALANCE_CELLS:
        text = charts[name]["queries"][0]["query"]
        assert 'r.device == "control"' in text, name
        assert 'r.device == "bms"' not in text, name


def test_the_chins_top_balance_figures_are_the_controllers():
    """The dashboard copies the targets. They must be the node file's, and
    the interval the controller's own."""
    sys.path.insert(0, str(BUILD.parent))
    try:
        import build
    finally:
        sys.path.remove(str(BUILD.parent))
    from monitoring import config
    from monitoring import drivers
    from monitoring.control import balance, spec
    node = config.load(str(REPO / "sites" / "blind1" / "downstairs.yaml"),
                       known_drivers=drivers.names())
    block = spec.load_balance(node, spec.load_control(node))
    assert build.CHINS_TOP_VOLTS == block["top_volts"]
    assert build.CHINS_SPREAD_BELOW_MV / 1000.0 == pytest.approx(
        block["spread_below"])
    assert build.CHINS_HOLD_HOURS * 3600 == block["hold"]
    assert build.CHINS_BALANCE_DAYS == balance.BALANCE_INTERVAL_DAYS
    assert block["push"]["longest"] == 5 * 86400
    note = [c for c in _charts(CHINS) if c["name"] == "About top balance"][0]
    assert "after five\ndays" in note["note"]


def test_the_chins_top_balance_cells_go_empty_when_the_controller_stops():
    charts = {chart["name"]: chart for chart in _charts(CHINS)}
    for name in ("Last top balance", "Push ends", "Top balance",
                 "Days since top balance", "Highest cell (target 3.50 V)",
                 "Cell spread (target under 10 mV)", "Hold left (of 2 h)"):
        assert "range(start: -10m)" in charts[name]["queries"][0]["query"]


def test_the_chins_push_columns_come_from_one_publish():
    """The push and its hours left are read from the same pass, so the
    hours left of a push that has ended are not shown beside it."""
    charts = {chart["name"]: chart for chart in _charts(CHINS)}
    for name in ("Top balance", "Push ends"):
        text = charts[name]["queries"][0]["query"]
        assert ('pivot(rowKey: ["_time"], columnKey: ["_field"], '
                'valueColumn: "_value")') in text, name
        assert "limit(n: 1)" in text, name
        assert "last()" not in text, name
    status = charts["Top balance"]["queries"][0]["query"]
    for field in ("push_active", "push_hours_left", "balance_hold_done"):
        assert 'r._field == "%s"' % field in status
    assert '"done"' in status
    assert 'r._field == "push_ends_at"' in charts["Push ends"]["queries"][0][
        "query"]


def test_the_victron_dashboard_reads_only_fields_the_controller_publishes():
    """The charge controller's cells read its fields. The absorption manager
    table reads the load controller, and only the fields it publishes."""
    from monitoring.control import absorption
    from monitoring.drivers import vedirect
    from tests.test_node_files import known_driver_fields
    settings = {field for field, *_ in vedirect.SETTINGS}
    _assert_reads_only(
        VICTRON, set(known_driver_fields()["vedirect"]) | settings,
        extra={"Absorption manager": set(absorption.PUBLISHED_FIELDS)})


def test_the_victron_absorption_manager_table_reads_the_load_controller():
    charts = {chart["name"]: chart for chart in _charts(VICTRON)}
    text = charts["Absorption manager"]["queries"][0]["query"]
    assert 'r.device == "control"' in text
    assert 'r.device == "mppt"' not in text
    from monitoring.control import absorption
    for field in absorption.PUBLISHED_FIELDS:
        assert 'r._field == "%s"' % field in text, field


def test_the_sok_dashboard_reads_only_fields_the_packs_publish():
    from monitoring.drivers import abc_bms
    from tests import abc_bms_fixtures
    _assert_reads_only(SOK, set(abc_bms.parse(abc_bms_fixtures.real_messages())))


def test_the_inverter_dashboard_reads_only_fields_the_inverter_publishes():
    from monitoring.runner import RESERVED_FIELDS
    from tests.test_node_files import known_driver_fields
    _assert_reads_only(INVERTER, set(known_driver_fields()["eg4_modbus"])
                       | set(RESERVED_FIELDS))


def test_the_sok_alarm_words_follow_the_drivers_bit_order():
    """Bit N of alarm_flags is the Nth protection state the driver reads."""
    sys.path.insert(0, str(BUILD.parent))
    try:
        import build
    finally:
        sys.path.remove(str(BUILD.parent))
    from monitoring.drivers import abc_bms
    assert [code for code, _words in build.SOK_PROTECTION] == [
        code for code, _description in abc_bms.PROTECTION_STATES]


def test_the_load_estimates_name_every_figure_the_blind_controller_measures():
    """A figure with no name of its own shows as its bare load and
    condition, so a renamed or added load would otherwise pass unnoticed."""
    import yaml
    from monitoring.control import meter
    node = yaml.safe_load((REPO / "sites" / "blind1" / "downstairs.yaml").read_text())
    loads = {name: dict(load, pump={"expect_amps": (30.0, 60.0)})
             for name, load in node["control"]["loads"].items()}
    wired_around = set(node["control"]["meter"]["wired_around"])
    conditions = {"branch": ["night", "day"], "pump": ["wet", "dry", "high"],
                  "inverter": [], "other": [""]}
    rows = ["base "]
    for output, kind in meter.Meter(
            {"charge": [], "shunt": {}, "wired_around": []}, loads).kinds.items():
        if output.split(".")[0] in wired_around:
            continue
        rows += ["%s %s" % (output, c) for c in conditions[kind]]
    (chart,) = [c for c in _charts() if c["name"] == "Load estimates"]
    text = chart["queries"][0]["query"]
    for row in rows:
        assert 'r.row == "%s"' % row in text, row


@pytest.mark.parametrize("path", BUILT + sorted(
    (REPO / "docs" / "dashboards" / "cloud").glob("*.json")))
def test_no_table_fixes_its_first_column(path):
    """Cloud does not draw a fixed first column, so the column that names
    each row would be missing."""
    tables = [c for c in _charts(path) if c["kind"] == "Table"]
    for chart in tables:
        assert chart["tableOptions"]["fixFirstColumn"] is False, chart["name"]


# -- the day estimates -------------------------------------------------------

def _cell(name):
    (chart,) = [c for c in _charts() if c["name"] == name]
    return chart


def test_the_estimate_cells_read_the_fields_the_estimate_publishes():
    """A renamed estimate field would otherwise blank the cells with no
    error."""
    import datetime
    import re
    from monitoring.control import estimate
    zone = datetime.timezone.utc
    suns = [{"sunrise": datetime.datetime(2026, 11, 14 + d, 6, tzinfo=zone),
             "sunset": datetime.datetime(2026, 11, 14 + d, 18, tzinfo=zone)}
            for d in (-1, 0, 1)]
    loads = {"cameras": {"type": "dc_branch", "shed_ladder": {"tiers": [
        {"below_pct": 50, "schedule": {"type": "never"}}]}}}
    results = {"base": {"amps": 1.0, "at": 1.0},
               "cameras": {"day": {"amps": 1.0, "at": 1.0},
                           "night": {"amps": 1.0, "at": 1.0}}}
    published = set(estimate.day_estimate(
        results, loads, datetime.datetime(2026, 11, 14, 12, tzinfo=zone),
        suns, lambda steps: "text"))
    table = _cell("Estimated energy for a day this long")
    patterns = re.findall(r"r\._field =~ /([^/]+)/",
                          table["queries"][0]["query"])
    assert len(patterns) == 2
    assert {f for f in published
            if any(re.search(pattern, f) for pattern in patterns)} == {
        "est_ah_normal", "est_ah_1", "est_text_1"}
    assert 'step: "normal"' in table["queries"][0]["query"]
    assert 'r._field == "est_day_hours"' in _cell(
        "Day length")["queries"][0]["query"]
    assert "est_day_hours" in published


def test_the_estimate_table_names_each_scenario_in_words():
    chart = _cell("Estimated energy for a day this long")
    assert [f["displayName"] for f in chart["fieldOptions"]] == [
        "kWh", "Scenario"]
    text = chart["queries"][0]["query"]
    assert "Normal: nothing shed, no irrigation" in text
    assert "keep(columns: [\"kwh\", \"scenario\"])" in text


def test_the_estimate_cells_show_nothing_once_the_controller_stops_publishing():
    for name in ("Estimated energy for a day this long", "Day length"):
        text = _cell(name)["queries"][0]["query"]
        assert "range(start: -30m)" in text
        assert "-2d" not in text



def test_the_estimates_use_the_volts_the_load_estimates_table_does():
    assert "volts = 13.2" in _cell(
        "Estimated energy for a day this long")["queries"][0]["query"]
    assert "r.amps * 13.2" in _cell("Load estimates")["queries"][0]["query"]


def test_the_last_24_hours_cell_ignores_the_dashboards_time_range():
    text = _cell("Load, last 24 hours")["queries"][0]["query"]
    assert "v.timeRange" not in text
    assert "-24h" in text
    assert "yield_total_kwh" in text and "cumulative_energy_wh" in text


def test_the_estimate_cells_need_a_controller_that_wrote_in_the_last_ten_minutes():
    for name in ("Estimated energy for a day this long", "Day length"):
        text = _cell(name)["queries"][0]["query"]
        assert 'r._field == "published_age_seconds"' in text
        assert "r._value <= 600.0" in text
        assert 'join(tables: {' in text and "f: fresh" in text


def test_the_last_24_hours_cell_needs_both_meters_to_cover_the_whole_window():
    text = _cell("Load, last 24 hours")["queries"][0]["query"]
    assert "limit = 900.0" in text
    assert "elapsed(unit: 1s)" in text
    assert 'cover(device: "shunt", field: "cumulative_energy_wh")' in text
    assert 'cover(device: "mppt", field: "yield_total_kwh")' in text
    assert "r.shunt_whole and r.mppt_whole" in text
    assert "0.8" not in text
    # The longest step, and both edges of the window.
    assert "float(v: r.longest) <= limit" in text
    assert "float(v: r.lo - int(v: start)) / 1000000000.0 <= limit" in text
    assert "float(v: int(v: now()) - r.hi) / 1000000000.0 <= limit" in text


def test_the_steps_the_24_hour_cell_checks_are_the_steps_it_adds_up():
    text = _cell("Load, last 24 hours")["queries"][0]["query"]
    cover = text[text.index("cover = (device, field)"):
                 text.index("shunt_whole =")]
    assert "range(start: -25h)" in cover
    assert "filter(fn: (r) => r._time >= start)" in cover
    sums = text[text.index("bank = from"):text.index("used = join")]
    assert sums.count("range(start: -25h)") == 2
    assert sums.count("r._time >= start") == 2


def test_the_last_24_hours_cell_shows_nothing_when_another_charger_ran():
    text = _cell("Load, last 24 hours")["queries"][0]["query"]
    assert 'into_wh: if r.charging > 0.5 then r.cumulative_energy_wh else 0.0' in text
    assert "into_wh: accumulator.into_wh + r.into_wh" in text
    assert "r.into_wh <= r.solar_wh + 50.0" in text


def test_the_daily_query_keeps_exactly_the_tables_columns():
    sys.path.insert(0, str(BUILD.parent))
    try:
        import build
    finally:
        sys.path.remove(str(BUILD.parent))
    text = build.QUERY.read_text()
    start = text.rindex("|> keep(")
    kept = text[start:text.index("\n    )", start)]
    for column in build.TABLE_COLUMNS:
        assert '"%s"' % column in kept
    assert kept.count('"') // 2 == len(build.TABLE_COLUMNS)


def test_the_night_average_counts_only_the_seconds_whose_energy_it_counts():
    """A step filed as charging adds no energy to the night's draw. Its time
    in the divisor would pull the average down by however long a charger
    ran in the dark."""
    text = (REPO / "docs" / "queries" / "blind1-daily-energy.flux").read_text()
    assert ("secs_out: if r.charging > 0.5 then 0.0 else float(v: r.elapsed)"
            in text)
    assert 'stat(name: "night_covered_s", col: "secs_out")' in text
    night = _cell("Night draw, last 24 hours")["queries"][0]["query"]
    assert ("secs: if r.charging > 0.5 then 0.0 else float(v: r.elapsed)"
            in night)
    assert "wh: if r.charging > 0.5 then 0.0 else r.cumulative_energy_wh" in (
        night)


def test_the_guide_says_a_shunt_sync_lands_in_that_days_ah_net():
    """The query takes every change in the remaining capacity, and a sync or
    clamp is one large change no charge crossed the shunt for."""
    guide = (REPO / "docs" / "operating.md").read_text()
    (row,) = [line for line in guide.splitlines()
              if line.startswith("| `ah_net` |")]
    assert "sync" in row and "clamp" in row
    assert "in the day's `ah_net`" in row


NEXT_MIDNIGHT ="date.truncate(t: date.add(d: 25h, to: %s), unit: 1d)"


def test_shunt_coverage_expects_the_real_length_of_the_local_day():
    """A day the clocks change on has 23 or 25 hours. Expecting 24 reads the
    short day as over 100 percent and the long one as a gap."""
    text = (REPO / "docs" / "queries" / "blind1-daily-energy.flux").read_text()
    coverage = text[text.index("coverage = shunt"):text.index("ah_net = shunt")]
    assert "next = " + NEXT_MIDNIGHT % "day" in coverage
    assert "date.add(d: 1d" not in coverage


@pytest.mark.parametrize("path", BUILT, ids=lambda p: p.name)
def test_every_day_wide_step_ends_at_its_own_next_midnight(path):
    for chart in _charts(path):
        for query in chart.get("queries", []):
            assert "date.add(d: 1d" not in query["query"], chart["name"]


def test_the_day_wide_steps_use_the_next_midnight():
    text = BUILD.read_text()
    assert text.count(NEXT_MIDNIGHT % "r.day") == 3


def test_a_generator_day_leaves_its_measured_load_blank():
    text = (REPO / "docs" / "queries" / "blind1-daily-energy.flux").read_text()
    assert "generator_wh = 500.0" in text
    assert 'drop(columns: ["load_wh"])' in text
    assert "est_load_wh" in text


def test_the_chins_dashboard_shows_the_switches_and_who_carries_the_current():
    names = [chart["name"] for chart in _charts(CHINS)]
    assert "Switches and protection" in names
    assert "Current by pack (positive is charging)" in names


def test_the_switch_cell_shows_an_open_switch_and_any_alarm_in_a_window():
    chart = [c for c in _charts(CHINS) if c["name"] == "Switches and protection"][0]
    text = chart["queries"][0]["query"]
    closed, raised = text.split("raised = ")
    assert "fn: min" in closed and "fn: max" not in closed
    assert "fn: max" in raised and "fn: min" not in raised
    assert '"protection raised"' in text
    assert 'sort(columns: ["_time"])' in text


def test_the_generator_dashboard_reads_only_fields_its_devices_publish():
    from tests.test_node_files import known_driver_fields
    fields = known_driver_fields()
    published = (set(fields["jbd"]) | set(fields["qinglan"])
                 | set(fields["vedirect"]) | set(fields["dht"]))
    _assert_reads_only(GENERATOR, published)


def test_the_generator_dashboard_shows_its_charge_voltage_climate_and_balance():
    names = {c["name"] for c in _charts(GENERATOR)}
    assert {"Generator charge, watts", "Generator charge, amps", "Bank volts",
            "Temperature", "Humidity", "Runs", "Last ran",
            "Since the Chins was balanced at the top"} <= names


def test_the_generator_charge_is_the_bank_charge_beyond_what_the_controller_made():
    chart = [c for c in _charts(GENERATOR) if c["name"] == "Generator charge, watts"][0]
    text = chart["queries"][0]["query"]
    assert "beyond = r.into - r.battery_watts" in text
    assert "if beyond > 0.0 then beyond else 0.0" in text


def test_a_generator_run_counts_a_full_bank_held_up_with_no_solar():
    chart = [c for c in _charts(GENERATOR) if c["name"] == "Runs"][0]
    text = chart["queries"][0]["query"]
    assert "r.battery_watts < 50.0 and r.volts >= 13.8" in text
    assert "r.elapsed > 30" in text


def test_the_charge_controller_holding_a_full_bank_is_not_a_generator_run():
    """In float under a small load the controller makes under 50 W with the
    bank at 13.8 V, and all of the bank's charge is its own. Only charge
    beyond what it made marks a charger holding the bank."""
    for chart in _charts(GENERATOR):
        for query in chart.get("queries", []):
            text = query["query"]
            if "running:" not in text:
                continue
            assert ("(watts > 0.0 and r.battery_watts < 50.0 and "
                    "r.volts >= 13.8)") in text, chart["name"]


def test_the_energy_in_range_sums_only_the_windows_that_count_as_running():
    """Charge beyond solar outside a run is the two meters differing."""
    chart = [c for c in _charts(GENERATOR)
             if c["name"] == "Energy in range, at least"][0]
    text = chart["queries"][0]["query"]
    tail = text[text.rindex("\ncharge\n"):]
    assert tail.index("filter(fn: (r) => r.running)") < tail.index(
        'sum(column: "watts")')


def test_the_balance_figure_needs_a_high_cell_and_a_small_spread():
    chart = [c for c in _charts(GENERATOR)
             if c["name"] == "Since the Chins was balanced at the top"][0]
    text = chart["queries"][0]["query"]
    assert "r.cell_max_volts >= 3.45 and r.cell_spread_volts <= 0.03" in text
    assert "not in the stored year" in text


def test_a_runs_hours_split_by_where_the_cells_are():
    chart = [c for c in _charts(GENERATOR) if c["name"] == "Runs"][0]
    text = chart["queries"][0]["query"]
    assert "r.cell_max < 3.45" in text
    assert "r.cell_max >= 3.45 and r.spread > 0.03" in text
    assert "r.cell_max >= 3.45 and r.spread <= 0.03" in text
    columns = [f["fieldName"] for f in chart["fieldOptions"]]
    assert {"charging_hours", "balancing_hours", "after_hours"} <= set(columns)


def test_the_generator_voltage_graph_includes_the_charge_controller():
    chart = [c for c in _charts(GENERATOR) if c["name"] == "Bank volts"][0]
    assert 'r.device == "mppt" and r._field == "battery_volts"' in (
        chart["queries"][0]["query"])


def test_the_estimate_rows_are_ordered_without_turning_a_step_name_into_a_number():
    text = _cell("Estimated energy for a day this long")["queries"][0]["query"]
    assert "int(v: r.step)" not in text
    assert 'r.step == "push" then "9"' in text

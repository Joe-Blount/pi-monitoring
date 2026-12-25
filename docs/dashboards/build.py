#!/usr/bin/env python3
"""Build the dashboards: the blind's energy, Chins pack and charge controller,
the garage's packs and inverter, and every machine's health.

docs/queries/blind1-daily-energy.flux is the one place the daily figures
are worked out. The dashboard's daily cells are that query, started from the
dashboard's time range instead of a fixed lookback, so the two cannot
disagree. Run this after changing the query and commit what it writes:

    python3 docs/dashboards/build.py

With --check it writes nothing and exits 1 if the committed dashboard is out
of date.

The health dashboard finds machines by their host readings, so a machine
added later appears on it with no change here.

The output is an InfluxDB template, the format the web interface's own
dashboard export writes, and imports there: Dashboards, Create Dashboard,
Import Dashboard. The older export format with a meta block is accepted by
that dialog and then saves nothing in InfluxDB Cloud.
"""

import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
QUERY = HERE.parent / "queries" / "blind1-daily-energy.flux"
LOADS_QUERY = HERE.parent / "queries" / "blind1-loads.flux"
ESTIMATES_QUERY = HERE.parent / "queries" / "blind1-estimates.flux"
OUT = HERE / "blind1-energy.json"
HEALTH_OUT = HERE / "pi-health.json"
CHINS_OUT = HERE / "blind1-chins.json"
VICTRON_OUT = HERE / "blind1-victron.json"
SOK_OUT = HERE / "garage-sok.json"
INVERTER_OUT = HERE / "garage-charge-inverter.json"
GENERATOR_OUT = HERE / "blind1-generator.json"

FIXED_START = "start = date.truncate(t: lookback, unit: 1d)\n"
PICKED_START = "start = date.truncate(t: v.timeRangeStart, unit: 1d)\n"
FINAL = "\nunion(\n"
NAMED_FINAL = "\ndaily = union(\n"

SUPPLY = """\
// Where the loads' power comes from, and where the surplus goes. Stacked,
// the two "loads from" series add up to the whole load. The top edge is the
// charge controller's output plus the battery's discharge. The shunt
// reports every minute and the controller every thirty seconds, so both are
// averaged over a common window of at least five minutes. A window missing
// either device is left out, and the lines are drawn straight across it.
// Heater draw crosses the shunt as charge and shows as surplus to the bank.
// Charge into the bank beyond what the controller made is drawn as
// "generator, charge beyond solar". It is a floor: the generator's power to
// the loads directly is in no meter, and it also holds any other charger.

w = if int(v: v.windowPeriod) < int(v: 5m) then 5m else v.windowPeriod

node = (device) =>
    from(bucket: "raw")
        |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
        |> filter(
            fn: (r) => r._measurement == "blind1" and r.node == "downstairs" and r.device == device,
        )

// The bank's power, split into charge and discharge reading by reading and
// only then averaged. A window that holds both would otherwise net them, and
// a cloud passing over would hide the battery's share.
bank = node(device: "shunt")
    |> filter(fn: (r) => r._field == "shunt_volts" or r._field == "shunt_amps")
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.shunt_volts and exists r.shunt_amps)
    |> map(fn: (r) => ({_time: r._time, watts: r.shunt_volts * r.shunt_amps}))

into = bank
    |> map(fn: (r) => ({_time: r._time, _field: "into", _value: if r.watts > 0.0 then r.watts else 0.0}))
    |> group(columns: ["_field"])
    |> aggregateWindow(every: w, fn: mean, createEmpty: false)

out = bank
    |> map(fn: (r) => ({_time: r._time, _field: "out", _value: if r.watts < 0.0 then 0.0 - r.watts else 0.0}))
    |> group(columns: ["_field"])
    |> aggregateWindow(every: w, fn: mean, createEmpty: false)

solar = node(device: "mppt")
    |> filter(fn: (r) => r._field == "battery_watts")
    |> group(columns: ["_field"])
    |> keep(columns: ["_time", "_field", "_value"])
    |> aggregateWindow(every: w, fn: mean, createEmpty: false)

both = union(tables: [into, out, solar])
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.into and exists r.out and exists r.battery_watts)

from_bank = both
    |> map(fn: (r) => ({_time: r._time, _field: "loads from battery", _value: r.out}))

from_solar = both
    |> map(
        fn: (r) => {
            direct = r.battery_watts - r.into

            return {_time: r._time, _field: "loads from solar",
                _value: if direct > 0.0 then direct else 0.0,
            }
        },
    )

to_bank = both
    |> map(
        fn: (r) =>
            ({_time: r._time, _field: "surplus to bank",
                _value: if r.into < r.battery_watts then r.into else r.battery_watts,
            }),
    )

from_generator = both
    |> map(
        fn: (r) =>
            ({_time: r._time, _field: "generator, charge beyond solar",
                _value: if r.into > r.battery_watts then r.into - r.battery_watts else 0.0,
            }),
    )

union(tables: [from_bank, from_solar, to_bank, from_generator])
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
"""

SOC = """\
// The Chins pack's state of charge, as the controller reads it and the
// shedding ladder follows it, and the shunt's. The shunt counts amp-hours for the whole bank and drifts
// from the packs between full charges.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs"
                and
                (r.device == "bms" or r.device == "shunt")
                and
                r._field == "state_of_charge_pct",
    )
    |> group(columns: ["device"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
    |> map(fn: (r) => ({_time: r._time, _value: r._value, _field: if r.device == "bms" then "Chins" else "shunt"}))
    |> group(columns: ["_field"])
"""

FULL_FOR = """\
// How long the bank has read full in every place the controller checks: the
// shunt's voltage high, its current at a tail, and the Chins at 100%. When it
// passes the controller's hold and the shunt still reads under its limit, the
// controller counts the shunt's state of charge as due a reset. See
// monitoring/control/resync.py.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs"
                and
                r.device == "control"
                and
                r._field == "resync_full_seconds",
    )
    |> aggregateWindow(every: v.windowPeriod, fn: max, createEmpty: false)
    |> map(fn: (r) => ({_time: r._time, _value: r._value / 60.0, _field: "minutes full"}))
    |> group(columns: ["_field"])
"""

# The Chins reports its own current and the shunt the whole bank's. The
# Weize pair has no meter of its own, so its share is the difference.
PACK_AMPS = """\
// The two devices read at different moments, so both are averaged over a
// common window of at least three minutes. A window missing either is left
// out.

w = if int(v: v.windowPeriod) < int(v: 3m) then 3m else v.windowPeriod

amps = from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs"
                and
                (r.device == "bms" and r._field == "pack_amps" or r.device == "shunt" and r._field == "shunt_amps"),
    )
    |> group(columns: ["_field"])
    |> aggregateWindow(every: w, fn: mean, createEmpty: false)
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.pack_amps and exists r.shunt_amps)
"""

PACK_CURRENT = PACK_AMPS + """
union(
    tables: [
        amps |> map(fn: (r) => ({_time: r._time, _field: "whole bank", _value: r.shunt_amps})),
        amps |> map(fn: (r) => ({_time: r._time, _field: "Chins", _value: r.pack_amps})),
        amps |> map(fn: (r) => ({_time: r._time, _field: "Weize pair", _value: r.shunt_amps - r.pack_amps})),
    ],
)
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
"""

PACK_SHARE = """\
// Each pack's share of the bank's current, in percent. A share of almost no
// current swings wildly, so a window is left out while the bank carries less
// than two amps either way. "Chins, by day" is the Chins's share of the
// day's throughput, charge and discharge alike, drawn a day wide. A share
// above 100 or below 0 means one pack is charging the other.

import "date"
import "math"
import "timezone"

option location = timezone.location(name: "America/Chicago")

""" + PACK_AMPS + """
moving = amps |> filter(fn: (r) => math.abs(x: r.shunt_amps) >= 2.0)

// The day's throughput from each reading's size, taken before any averaging,
// so charge and discharge add rather than cancel. The sizes are averaged over
// three-minute windows and only windows holding both devices count, so a gap
// in one device does not tilt the day. Three minutes divides the day, and
// each window counts on the day it starts, so no window crosses midnight and
// a whole day's figure does not change with the dashboard's zoom. A day the
// range cuts holds only the part inside the range.
daily = from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs"
                and
                (r.device == "bms" and r._field == "pack_amps" or r.device == "shunt" and r._field == "shunt_amps"),
    )
    |> map(fn: (r) => ({r with _value: math.abs(x: r._value)}))
    |> group(columns: ["_field"])
    |> aggregateWindow(every: 3m, fn: mean, createEmpty: false, timeSrc: "_start")
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.pack_amps and exists r.shunt_amps)
    |> map(fn: (r) => ({day: date.truncate(t: r._time, unit: 1d), chins: r.pack_amps, bank: r.shunt_amps}))
    |> group(columns: ["day"])
    |> reduce(
        identity: {chins: 0.0, bank: 0.0},
        fn: (r, accumulator) => ({chins: accumulator.chins + r.chins, bank: accumulator.bank + r.bank}),
    )
    |> group()
    |> filter(fn: (r) => r.bank > 0.0)
    |> map(fn: (r) => ({day: r.day, _value: 100.0 * r.chins / r.bank}))

union(
    tables: [
        moving |> map(fn: (r) => ({_time: r._time, _field: "Chins", _value: 100.0 * r.pack_amps / r.shunt_amps})),
        moving
            |> map(fn: (r) => ({_time: r._time, _field: "Weize pair", _value: 100.0 - 100.0 * r.pack_amps / r.shunt_amps})),
        daily |> map(fn: (r) => ({_time: r.day, _field: "Chins, by day", _value: r._value})),
        daily
            |> map(
                fn: (r) =>
                    ({_time: date.sub(d: 1s, from: date.truncate(t: date.add(d: 25h, to: r.day), unit: 1d)), _field: "Chins, by day", _value: r._value}),
            ),
    ],
)
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
"""

NIGHT = """\
// The bank's average draw while the charge controller produced nothing, over
// the last 24 hours whatever the dashboard's range. Night is a five-minute
// bin in which every controller reading shows no panel power, cut in UTC.
// A shunt step longer than two and a half poll intervals spans a gap. It is
// left out, and so is the time it covers. A step filed as charging adds no
// energy, so it adds no time either.

import "date"
import "timezone"

bin = 5m
poll = 60s
start = -24h

shunt = from(bucket: "raw")
    |> range(start: -25h)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "shunt"
                and
                (r._field == "cumulative_energy_wh" or r._field == "charging"),
    )
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.cumulative_energy_wh and exists r.charging)
    |> sort(columns: ["_time"])
    |> difference(columns: ["cumulative_energy_wh"], nonNegative: true, keepFirst: true)
    |> elapsed(unit: 1s)
    |> filter(
        fn: (r) =>
            exists r.cumulative_energy_wh and r._time >= date.add(d: start, to: now())
                and
                r.elapsed * 2 <= 5 * int(v: poll) / int(v: 1s),
    )
    |> map(
        fn: (r) =>
            ({
                bin: date.truncate(t: r._time, unit: bin, location: timezone.utc),
                wh: if r.charging > 0.5 then 0.0 else r.cumulative_energy_wh,
                secs: if r.charging > 0.5 then 0.0 else float(v: r.elapsed),
            }),
    )

dark = from(bucket: "raw")
    |> range(start: start)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "mppt"
                and
                r._field == "pv_watts",
    )
    |> group()
    |> map(fn: (r) => ({bin: date.truncate(t: r._time, unit: bin, location: timezone.utc), pv: r._value}))
    |> group(columns: ["bin"])
    |> max(column: "pv")
    |> group()
    |> filter(fn: (r) => r.pv <= 0.0)
    |> keep(columns: ["bin"])

join(tables: {s: shunt, d: dark}, on: ["bin"])
    |> reduce(
        identity: {wh: 0.0, secs: 0.0},
        fn: (r, accumulator) => ({wh: accumulator.wh + r.wh, secs: accumulator.secs + r.secs}),
    )
    |> map(fn: (r) => ({_value: r.wh * 3600.0 / r.secs}))
"""


LOAD_24H = """\
// What the loads used over the last 24 hours, in kilowatt-hours, whatever the
// dashboard's range. The charge controller's yield is what the panels made.
// What the bank kept is what the shunt counted in less what it counted out,
// so the loads used the yield less that net. The shunt's energy counter
// rises in either direction, so each rise between two readings is filed by
// the charging flag on the later reading, as in the daily energy query. A
// step that spans a gap in the readings is kept whole, and a gap that spans
// a change of direction files energy on the wrong side. So nothing is shown
// unless both meters have readings with no step between two of them longer
// than 15 minutes, and a first and a last reading within 15 minutes of the
// ends of the window. A partial day of yield set against a whole day of the
// bank's energy, or the reverse, would be a wrong figure.
//
// Self-heating packs draw their heaters from the charge current through the
// shunt, so that energy is in the bank's net without being stored. It is not
// in this figure, which is the loads alone plus the wiring loss between the
// two meters.

import "date"

start = date.add(d: -24h, to: now())

// The longest step, in seconds, that a meter may leave between two readings,
// and how far from the ends of the window its first and last reading may lie.
limit = 900.0

// Whether one meter's readings in the window have no long step and reach both
// ends of it. It reads the same 25 hours the sums below read and keeps the
// steps that end inside the window, which are the steps the sums add up. So
// the step that crosses the start of the window counts towards the longest
// step.
cover = (device, field) =>
    from(bucket: "raw")
        |> range(start: -25h)
        |> filter(
            fn: (r) =>
                r._measurement == "blind1" and r.node == "downstairs" and r.device == device
                    and
                    r._field == field,
        )
        |> group()
        |> sort(columns: ["_time"])
        |> elapsed(unit: 1s)
        |> filter(fn: (r) => r._time >= start)
        |> reduce(
            identity: {longest: 0, lo: int(v: now()), hi: 0},
            fn: (r, accumulator) =>
                ({
                    longest: if r.elapsed > accumulator.longest then r.elapsed else accumulator.longest,
                    lo: if int(v: r._time) < accumulator.lo then int(v: r._time) else accumulator.lo,
                    hi: if int(v: r._time) > accumulator.hi then int(v: r._time) else accumulator.hi,
                }),
        )
        |> map(
            fn: (r) =>
                ({
                    key: 1,
                    whole: float(v: r.longest) <= limit
                        and
                        float(v: r.lo - int(v: start)) / 1000000000.0 <= limit
                        and
                        float(v: int(v: now()) - r.hi) / 1000000000.0 <= limit,
                }),
        )

shunt_whole = cover(device: "shunt", field: "cumulative_energy_wh")
    |> rename(columns: {whole: "shunt_whole"})

mppt_whole = cover(device: "mppt", field: "yield_total_kwh")
    |> rename(columns: {whole: "mppt_whole"})

bank = from(bucket: "raw")
    |> range(start: -25h)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "shunt"
                and
                (r._field == "cumulative_energy_wh" or r._field == "charging"),
    )
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.cumulative_energy_wh and exists r.charging)
    |> sort(columns: ["_time"])
    |> difference(columns: ["cumulative_energy_wh"], nonNegative: true)
    |> filter(fn: (r) => exists r.cumulative_energy_wh and r._time >= start)
    |> map(
        fn: (r) =>
            ({
                key: 1,
                into_wh: if r.charging > 0.5 then r.cumulative_energy_wh else 0.0,
                net_wh: if r.charging > 0.5 then r.cumulative_energy_wh else 0.0 - r.cumulative_energy_wh,
            }),
    )
    |> group(columns: ["key"])
    |> reduce(
        identity: {into_wh: 0.0, net_wh: 0.0},
        fn: (r, accumulator) => ({into_wh: accumulator.into_wh + r.into_wh, net_wh: accumulator.net_wh + r.net_wh}),
    )

solar = from(bucket: "raw")
    |> range(start: -25h)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "mppt"
                and
                r._field == "yield_total_kwh",
    )
    |> group()
    |> sort(columns: ["_time"])
    |> difference(nonNegative: true)
    |> filter(fn: (r) => exists r._value and r._time >= start)
    |> map(fn: (r) => ({key: 1, solar_wh: r._value * 1000.0}))
    |> group(columns: ["key"])
    |> sum(column: "solar_wh")

used = join(tables: {b: bank, s: solar}, on: ["key"])

covered = join(tables: {s: shunt_whole, m: mppt_whole}, on: ["key"])
    |> filter(fn: (r) => r.shunt_whole and r.mppt_whole)

// The bank can take no more charge than the charge controller made, bar the
// meters' rounding, which the 50 Wh covers. More means another charger ran,
// such as a generator, and the sum would read low or negative, so nothing is
// shown. A shorter run that stays under the yield is not caught.
join(tables: {u: used, c: covered}, on: ["key"])
    |> filter(fn: (r) => r.into_wh <= r.solar_wh + 50.0)
    |> map(fn: (r) => ({_value: (r.solar_wh - r.net_wh) / 1000.0}))
"""


def daily(query, tail):
    """The daily query, started from the dashboard's range, with `tail`.

    `tail` is Flux that reads the query's result as `daily`. With no tail the
    query is returned as it stands, for a table.
    """
    if FIXED_START not in query or FINAL not in query:
        raise SystemExit(
            "%s no longer has the start line or the final union this builder "
            "rewrites" % QUERY)
    query = query.replace(FIXED_START, PICKED_START)
    query = query.replace(
        "// How far back. Truncated to local midnight so the first day is whole. A day\n"
        "// short of thirty, so the first day stays inside a bucket kept for thirty.\n"
        "lookback = -29d\n\n", "")
    if tail is None:
        return query
    return query.replace(FINAL, NAMED_FINAL) + "\n" + tail


def steps(pairs):
    """Daily totals as flat lines, one per field, a day wide each.

    Each day is drawn from its midnight to a second before the next, so
    adjacent days meet in a vertical step and read like bars. Ending a
    second early keeps a day's end ahead of the next day's start once sorted.
    The next midnight is found by truncating 25 hours on, so a day of 23 or
    25 hours, when the clocks change, ends at its own midnight.
    """
    series = ",\n        ".join(
        'daily |> map(fn: (r) => ({day: r.day, _field: "%s", _value: r.%s}))'
        % (label, column) for label, column in pairs)
    return """\
picked = union(
    tables: [
        %s,
    ],
)

union(
    tables: [
        picked |> map(fn: (r) => ({r with _time: r.day})),
        picked |> map(fn: (r) => ({r with _time: date.sub(d: 1s, from: date.truncate(t: date.add(d: 25h, to: r.day), unit: 1d))})),
    ],
)
    |> drop(columns: ["day"])
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
""" % series


PALETTE = [
    {"name": "Nineteen Eighty Four", "type": "scale", "hex": "#31C0F6"},
    {"name": "Nineteen Eighty Four", "type": "scale", "hex": "#A500A5"},
    {"name": "Nineteen Eighty Four", "type": "scale", "hex": "#FF7E27"},
]

TEXT = [{"name": "laser", "type": "text", "hex": "#00C9FF"}]


def xy(name, text, unit, position="overlaid"):
    y = {"name": "y", "label": unit, "base": "10", "scale": "linear"}
    return {
        "name": name,
        "kind": "Xy",
        "queries": [{"query": text}],
        "geom": "line",
        "xCol": "_time",
        "yCol": "_value",
        "position": position,
        "colors": PALETTE,
        "axes": [{"name": "x", "base": "10", "scale": "linear"}, y],
    }


def single(name, text, suffix, decimals=0, colors=None):
    return {
        "name": name,
        "kind": "Single_Stat",
        "queries": [{"query": text}],
        "suffix": suffix,
        "decimalPlaces": decimals,
        "colors": colors or TEXT,
    }


TABLE_COLUMNS = [
    "day", "bank_in_wh", "bank_out_wh", "bank_net_wh", "ah_net", "solar_wh",
    "load_wh", "direct_solar_wh", "other_charge_wh", "est_load_wh",
    "night_load_wh", "night_hours", "night_avg_w", "solar_wh_check",
    "shunt_coverage_pct",
]

#: Names that say more than the field does. The others show as they are.
TABLE_NAMES = {
    "other_charge_wh": "other charge, at least (generator)",
    "est_load_wh": "load, estimated on generator days",
}


def table(name, text):
    return {
        "name": name,
        "kind": "Table",
        "queries": [{"query": text}],
        "timeFormat": "YYYY-MM-DD",
        "decimalPlaces": 0,
        "enforceDecimals": True,
        "colors": TEXT,
        "tableOptions": {
            "verticalTimeAxis": True,
            "wrapping": "truncate",
            # Cloud does not draw a fixed first column at all.
            "fixFirstColumn": False,
            "sortBy": "day",
        },
        "fieldOptions": [{"fieldName": c,
                          "displayName": TABLE_NAMES.get(c, c),
                          "visible": True}
                         for c in TABLE_COLUMNS],
    }


def note(name, text):
    return {"name": name, "kind": "Markdown", "note": text}


LOADS_COLUMNS = [
    ("load", "load"),
    ("amps", "A"),
    ("watts_at_13v2", "W"),
    ("measured", "measured"),
]

LOADS_NOTE = """\
The controller measures each load as the step in the bank's current when \
it switches that load, with no charge coming in and nothing else \
switching. It keeps the latest figure for each and publishes it on every \
pass, so a figure stays in the table until a newer one replaces it.

The cameras are measured at night and by day apart, because their \
infrared lights draw at night. A switch in twilight is not measured. The \
far cameras start five minutes after the near ones, so each group's start \
is a step of its own.

**Base load** is the bank's mean draw over the ten minutes after every \
relay load has been off for ten.

The pump is measured as it starts, with the inverter that starts just \
before it.

Values from tests made by hand:

| Load | A | Measured |
|---|---|---|
| Pump moving water, with inverter | 46.4 | 2026-11-14, controller run |
| Pump running dry, with inverter | 17.4 | 2026-11-14, controller run |
| Far cameras by day | 2.0 | 2026-11-14, walk-down |
| Near cameras by day | 2.4 | 2026-11-14, walk-down, hand reading |
| Base load by day | 1.6 | 2026-11-14, walk-down, hand reading |
| Far cameras at night | 2.9 | 2026-11-14, walk-down |
| Near cameras at night | 3.4 | 2026-11-14, walk-down |
| Base load at night | 1.8 | 2026-11-14, walk-down |
"""


ESTIMATES_COLUMNS = [
    ("kwh", "kWh"),
    ("scenario", "Scenario"),
]

DAY_LENGTH = """\
// Today's hours between sunrise and sunset, as the controller placed them
// when it last worked out the day's estimates. Only the last half hour is
// read, so the cell goes empty about half an hour after the controller starts
// to withhold the estimate. It also needs the controller to have written its
// document in the last ten minutes. The collector keeps republishing the
// last document a stopped controller wrote, with a fresh stamp, and the age
// it reports for that document is what shows the controller has stopped.

control = from(bucket: "raw")
    |> range(start: -30m)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "control",
    )

fresh = control
    |> filter(fn: (r) => r._field == "published_age_seconds")
    |> last()
    |> filter(fn: (r) => r._value <= 600.0)
    |> group()
    |> map(fn: (r) => ({key: 1, age: r._value}))
    |> keep(columns: ["key"])
    |> unique(column: "key")

hours = control
    |> filter(fn: (r) => r._field == "est_day_hours")
    |> last()
    |> group()
    |> map(fn: (r) => ({key: 1, _value: r._value}))

join(tables: {h: hours, f: fresh}, on: ["key"])
    |> keep(columns: ["_value"])
"""

ESTIMATES_NOTE = """\
The estimates answer one question: what would a day as long as today's use \
if the cameras stood at each level all day? The controller works them out \
from the figures in the load estimates table and the hours each level \
allows. It works them out again when a figure changes or the day does. The \
table goes empty about half an hour after the controller starts to \
withhold them, and ten minutes after the controller stops writing its \
document.

**Normal** has nothing shed. Each row after it is a level of the shed \
ladder, described in words. Every camera group is put at that level. Levels \
are lined up by position, not by battery charge. A group with fewer levels \
stays at its deepest.

When the node has a push to top balance, the last row is **Push to top \
balance**. It is nothing shed, with the push's limits laid over it. The \
recorder counts as off in each gap of its cameras that is at least its \
minimum gap.

The estimates count every pack in the bank. While the **Weize pair** cell \
reads NOT CARRYING LOAD, the Chins carries the whole bank alone, and the \
bank holds less than the estimates assume.

The base load runs all day. The cameras draw their night figure between \
sunset and sunrise. The pump, the fans and the heaters are not counted. \
Loads wired around their relay are part of the base load. A camera group \
that the node file turns off, but that its wiring leaves running, counts at \
every level.

A group measured only by day, or only by night, uses that one figure for \
the whole day. The estimate then reads low if only a day figure exists, and \
high if only a night figure exists.

Amp-hours become kilowatt-hours at 13.2 V, as in the load estimates table. \
**Load, last 24 hours** is what the loads actually used: the charge \
controller's yield less what the bank kept. It shows nothing unless the \
shunt and the charge controller both have readings with no gap of more than \
15 minutes between two of them, and a first and a last reading within 15 \
minutes of the ends of the 24 hours. It also shows nothing when the bank \
took in more charge than the charge controller made, which means another \
charger ran, such as a generator. A shorter run is not caught, and the cell \
then reads low by that charger's energy.
"""


def estimates_table():
    chart = status_table("Estimated energy for a day this long",
                         ESTIMATES_QUERY.read_text(), "",
                         ESTIMATES_COLUMNS)
    chart["decimalPlaces"] = 2
    return chart


def loads_table():
    chart = status_table("Load estimates", LOADS_QUERY.read_text(), "load",
                         LOADS_COLUMNS)
    chart["decimalPlaces"] = 2
    chart["timeFormat"] = "YYYY-MM-DD HH:mm"
    return chart


def dashboard(meta_name, name, description, cells):
    """An InfluxDB template holding one dashboard.

    `cells` is (x, y, w, h, chart) on the dashboard's twelve-column grid.
    """
    charts = []
    for x, y, w, h, chart in cells:
        placed = {"name": chart["name"], "xPos": x, "yPos": y,
                  "width": w, "height": h}
        placed.update((k, v) for k, v in chart.items() if k != "name")
        charts.append(placed)
    return [{
        "apiVersion": "influxdata.com/v2alpha1",
        "kind": "Dashboard",
        "metadata": {"name": meta_name},
        "spec": {"name": name, "description": description, "charts": charts},
    }]


def build():
    query = QUERY.read_text()
    # (x, y, w, h, chart) on the dashboard's twelve-column grid.
    cells = [
        (0, 0, 9, 4, xy("Where the load's power comes from", SUPPLY, "W",
                        position="stacked")),
        (9, 0, 3, 6, single("Night draw, last 24 hours", NIGHT, " W")),
        (0, 4, 9, 2, xy("State of charge", SOC, "%")),
        (0, 6, 6, 3, xy("Daily energy, bank",
                        daily(query, steps([
                            ("bank in (shunt)", "bank_in_wh"),
                            ("bank out (shunt)", "bank_out_wh"),
                            ("other charge, at least (generator)",
                             "other_charge_wh")])),
                        "Wh")),
        (6, 6, 6, 3, xy("Daily energy, system",
                        daily(query, steps([
                            ("solar", "solar_wh"),
                            ("load", "load_wh"),
                            ("load, estimated on generator days",
                             "est_load_wh")])),
                        "Wh")),
        (0, 9, 12, 4, table("Daily energy", daily(query, None))),
        (0, 13, 6, 3, xy("Current by pack (positive is charging)", PACK_CURRENT,
                         "A")),
        (6, 13, 6, 3, xy("Share of the bank's current", PACK_SHARE, "%")),
        (0, 16, 7, 7, loads_table()),
        (7, 16, 5, 7, note("How loads are measured", LOADS_NOTE)),
        (0, 23, 8, 3, xy("Time the bank has read full", FULL_FOR, "min")),
        (8, 23, 4, 3, status_table("Weize pair", PAIR_STATUS, "read",
                                   PAIR_COLUMNS)),
        (0, 26, 8, 5, estimates_table()),
        (8, 26, 4, 3, single("Load, last 24 hours", LOAD_24H, " kWh", 2)),
        (8, 29, 4, 2, single("Day length", DAY_LENGTH, " h", 1)),
        (0, 31, 12, 4, note("How the day estimates are made", ESTIMATES_NOTE)),
    ]
    return dashboard(
        "blind-energy", "Blind energy",
        "The blind's battery bank and solar, from the shunt and the charge "
        "controller.", cells)


# Every machine is found by the fields its host device publishes, never by
# name, so the dashboard needs no edit when a machine is added. Each series
# is one machine, labelled by its measurement (the site) and node.

def health_graph(field, divisor=None):
    """One line per machine, the field divided by `divisor` when given."""
    convert = ("" if divisor is None else
               "    |> map(fn: (r) => ({r with _value: r._value / %s}))\n" % divisor)
    return """\
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._field == "%s")
    |> group(columns: ["_measurement", "node"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
%s""" % (field, convert)


MACHINES = """\
// One row per machine that has reported in the last week, newest readings.
// A machine that stops reporting stays listed, and "seen" says how long ago.

import "math"

// Strings and numbers are read apart: one stream holding both is a type
// conflict for every function that touches _value. Each filter is a plain
// comparison, so storage applies it and last() before anything is read.
latest = from(bucket: "raw")
    |> range(start: -7d)
    |> filter(
        fn: (r) =>
            r.device == "host"
                and
                r._field =~ /^(uptime_seconds|cpu_temp_f|load_per_core|mem_used_pct|swap_used_pct|root_used_pct|code_dirty|code_installed_time)$/,
    )
    |> last()

text = from(bucket: "raw")
    |> range(start: -7d)
    |> filter(fn: (r) => r.device == "host" and r._field =~ /^(ip|code_commit|code_branch)$/)
    |> last()

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))

seen = latest
    |> filter(fn: (r) => r._field == "uptime_seconds")
    |> map(fn: (r) => ({r with _field: "seen", _value: ago(t: r._time) + " ago"}))

uptime = latest
    |> filter(fn: (r) => r._field == "uptime_seconds")
    |> map(fn: (r) => ({r with _field: "up", _value: string(v: duration(v: int(v: r._value) * 1000000000))}))

numbers = latest
    |> filter(
        fn: (r) =>
            r._field == "cpu_temp_f" or r._field == "load_per_core" or r._field == "mem_used_pct"
                or
                r._field == "swap_used_pct" or r._field == "root_used_pct",
    )
    |> map(fn: (r) => ({r with _value: string(v: math.round(x: r._value * 100.0) / 100.0)}))

dirty = latest
    |> filter(fn: (r) => r._field == "code_dirty")
    |> map(
        fn: (r) =>
            ({r with
                _value: if r._value > 0.5 then "local changes" else if r._value < -0.5 then "unknown" else "clean",
            }),
    )

installed = latest
    |> filter(fn: (r) => r._field == "code_installed_time")
    |> map(
        fn: (r) =>
            ({r with _value: ago(t: time(v: int(v: r._value) * 1000000000)) + " ago"}),
    )

union(tables: [seen, uptime, numbers, text, dirty, installed])
    |> group(columns: ["_measurement", "node"])
    |> pivot(rowKey: ["_measurement", "node"], columnKey: ["_field"], valueColumn: "_value")
    |> group()
    |> rename(columns: {_measurement: "site"})
    |> sort(columns: ["site", "node"])
"""

MACHINE_COLUMNS = [
    ("site", "site"), ("node", "node"), ("seen", "seen"), ("up", "up"),
    ("ip", "address"), ("cpu_temp_f", "CPU F"), ("load_per_core", "load/core"),
    ("mem_used_pct", "mem %"), ("swap_used_pct", "swap %"),
    ("root_used_pct", "disk %"), ("code_commit", "commit"),
    ("code_branch", "branch"), ("code_dirty", "checkout"),
    ("code_installed_time", "installed"),
]


def machines_table():
    chart = table("Machines", MACHINES)
    chart["timeFormat"] = ""
    chart["tableOptions"]["sortBy"] = "site"
    chart["fieldOptions"] = [
        {"fieldName": field, "displayName": label, "visible": True}
        for field, label in MACHINE_COLUMNS]
    return chart


def build_health():
    cells = [
        (0, 0, 12, 3, machines_table()),
        (0, 3, 6, 3, xy("CPU temperature", health_graph("cpu_temp_f"), "F")),
        (6, 3, 6, 3, xy("Load per core", health_graph("load_per_core"), "")),
        (0, 6, 4, 3, xy("Memory used", health_graph("mem_used_pct"), "%")),
        (4, 6, 4, 3, xy("Swap used", health_graph("swap_used_pct"), "%")),
        (8, 6, 4, 3, xy("Disk used", health_graph("root_used_pct"), "%")),
        # A graph axis has one unit, so uptime is drawn in days; the table
        # gives it as days, hours and minutes.
        (0, 9, 12, 2, xy("Uptime", health_graph("uptime_seconds", "86400.0"),
                         "days")),
    ]
    return dashboard(
        "pi-health", "Pi health",
        "Every machine that reports host readings, found by its readings.",
        cells)


# The blind's Chins pack, read by the downstairs node's bms device. The cell
# and temperature graphs match fields by pattern, so a pack with more cells
# or sensors fills them with no change here.

def chins(body):
    return """\
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms")
%s""" % body


CHINS_SWITCHES = """\
// The pack's charge and discharge switches and its alarms over time. A switch
// shows 1 when it was closed for the whole window and 0 when it was open at
// any time in it. "protection raised" shows 1 when the pack had any alarm set
// at any time in the window. A window with no reading is left out. A pack
// that trips its overvoltage protection shows the charge switch open until
// its cells relax, and the bank's other packs carry the load meanwhile.

base = from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms")

closed = base
    |> filter(fn: (r) => r._field == "charge_mosfet_on" or r._field == "discharge_mosfet_on")
    |> aggregateWindow(every: v.windowPeriod, fn: min, createEmpty: false)
    |> map(
        fn: (r) =>
            ({r with _field: if r._field == "charge_mosfet_on" then "charge switch closed" else "discharge switch closed"}),
    )

raised = base
    |> filter(fn: (r) => r._field == "protection_flags")
    |> aggregateWindow(every: v.windowPeriod, fn: max, createEmpty: false)
    |> map(fn: (r) => ({r with _field: "protection raised", _value: if r._value > 0.0 then 1.0 else 0.0}))

union(tables: [closed, raised])
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
"""


def chins_graph(pattern, scale=None):
    convert = ("" if scale is None else
               "    |> map(fn: (r) => ({r with _value: r._value * %s}))\n" % scale)
    return chins("""\
    |> filter(fn: (r) => r._field =~ /%s/)
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
%s""" % (pattern, convert))


def chins_latest(field, scale=None):
    convert = ("" if scale is None else
               "    |> map(fn: (r) => ({r with _value: r._value * %s}))\n" % scale)
    return """\
// The newest reading in the last hour. Empty when the pack has not answered
// for an hour, rather than an old number shown as current.
from(bucket: "raw")
    |> range(start: -1h)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms"
                and
                r._field == "%s",
    )
    |> last()
%s""" % (field, convert)


#: The protection word's bits, as the JBD protocol numbers them from 0.
PROTECTION_BITS = [
    "cell over volts", "cell under volts", "pack over volts",
    "pack under volts", "charge too hot", "charge too cold",
    "discharge too hot", "discharge too cold", "charge over current",
    "discharge over current", "short circuit", "front end chip error",
    "switches locked",
]

#: Cells the balancing word can name: bit N is cell N + 1. As many as the
#: driver accepts.
BALANCING_CELLS = 32


def bit_names(names):
    """Flux naming every set bit of `v`, comma separated.

    Bits above the named ones are shown as their value, so an alarm with no
    name is never an empty cell.
    """
    parts = [
        '(if v / %d %% 2 == 1 then "%s, " else "")' % (1 << bit, name)
        for bit, name in enumerate(names)]
    top = 1 << len(names)
    parts.append('(if v >= %d then "other bits " + string(v: v - v %% %d) + ", " else "")'
                 % (top, top))
    parts = " +\n        ".join(parts)
    return "strings.trimSuffix(\n    v:\n        %s,\n    suffix: \", \",\n)" % parts


CHINS_STATUS = """\
// The pack's own switches and alarms, newest reading in the last day. Each
// field is its own latest value; "read" is how long ago the pack last
// answered at all. Protection names each alarm the pack has raised, and
// balancing names each cell it is bleeding.

import "strings"

protection = (v) =>
    %s

balancing = (v) =>
    %s

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))

latest = from(bucket: "raw")
    |> range(start: -1d)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms"
                and
                r._field =~ /^(charge_mosfet_on|discharge_mosfet_on|protection_flags|balancing_flags|commands_unanswered)$/,
    )
    |> last()

states = latest
    |> map(
        fn: (r) =>
            ({r with
                _value:
                    if r._field =~ /mosfet/ then
                        if r._value > 0.5 then "on" else "OFF"
                    else if r._value == 0.0 and r._field =~ /flags/ then
                        "none"
                    else if r._field == "protection_flags" then
                        protection(v: int(v: r._value))
                    else if r._field == "balancing_flags" then
                        "cells " + balancing(v: int(v: r._value))
                    else
                        string(v: int(v: r._value)),
            }),
    )

read = latest
    |> group()
    |> max(column: "_time")
    |> map(fn: (r) => ({r with _field: "read", _value: ago(t: r._time) + " ago"}))

union(tables: [states |> group(), read])
    |> keep(columns: ["_measurement", "_field", "_value"])
    |> pivot(rowKey: ["_measurement"], columnKey: ["_field"], valueColumn: "_value")
""" % (bit_names(PROTECTION_BITS),
       bit_names([str(cell + 1) for cell in range(BALANCING_CELLS)]))

CHINS_STATUS_COLUMNS = [
    ("read", "read"), ("charge_mosfet_on", "charging"),
    ("discharge_mosfet_on", "discharging"),
    ("protection_flags", "protection"), ("balancing_flags", "balancing"),
    ("commands_unanswered", "unanswered"),
]

#: Background colours by state of charge: red under 25, amber under 50, green
#: above. The bands are the camera ladder's 25 and 50 percent tiers in
#: sites/blind1/downstairs.yaml, copied rather than read, so they need
#: changing by hand if those tiers move.
SOC_COLORS = [
    {"name": "base", "type": "background", "hex": "#DC4E58", "value": 0},
    {"name": "c", "type": "background", "hex": "#FFB94A", "value": 25},
    {"name": "c", "type": "background", "hex": "#34BB55", "value": 50},
]


def chins_status_table():
    chart = table("Pack status", CHINS_STATUS)
    chart["timeFormat"] = ""
    chart["tableOptions"]["sortBy"] = "read"
    chart["fieldOptions"] = [
        {"fieldName": field, "displayName": label, "visible": True}
        for field, label in CHINS_STATUS_COLUMNS]
    return chart


# Top balance, as the downstairs controller judges it from the Chins' cells.
# See monitoring/control/balance.py and the balance block in
# sites/blind1/downstairs.yaml. The figures are copied rather than read, and a
# test holds them to the node file and to the controller.

#: The highest cell must reach this many volts.
CHINS_TOP_VOLTS = 3.50
#: The spread between the highest and the lowest cell must be under this.
CHINS_SPREAD_BELOW_MV = 10
#: Both must hold this long, without a break.
CHINS_HOLD_HOURS = 2
#: A balance is due this many days after the last one.
CHINS_BALANCE_DAYS = 15


def chins_control(body):
    """The downstairs controller's own fields, newest in the last ten
    minutes, so a cell is empty once the controller stops publishing rather
    than showing an old figure as current."""
    return """\
from(bucket: "raw")
    |> range(start: -10m)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "control",
    )
%s""" % body


def chins_control_latest(field, scale=None):
    convert = ("" if scale is None else
               "    |> map(fn: (r) => ({r with _value: r._value * %s}))\n" % scale)
    return chins_control("""\
    |> filter(fn: (r) => r._field == "%s")
    |> last()
%s""" % (field, convert))


CHINS_LAST_BALANCE = """\
// When the Chins last reached top balance, in this browser's time. Empty when
// none is recorded, or when the controller has not published for ten minutes.
""" + chins_control("""\
    |> filter(fn: (r) => r._field == "last_balance_time")
    |> last()
    |> map(fn: (r) => ({_time: time(v: int(v: r._value) * 1000000000), _value: r._value}))
    |> keep(columns: ["_time"])
""")

def chins_control_newest(fields):
    """The downstairs controller's newest publish in the last ten minutes,
    as one row with a column for each of `fields`. The controller publishes
    its fields together, so every column comes from the same pass, and a
    field the pass left out is absent rather than an older value."""
    named = "\n                    or\n                    ".join(
        'r._field == "%s"' % field for field in fields)
    return """\
from(bucket: "raw")
    |> range(start: -10m)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "control"
                and
                (%s),
    )
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> group()
    |> sort(columns: ["_time"], desc: true)
    |> limit(n: 1)
""" % named


CHINS_BALANCE_STATUS = """\
// Top balance as the controller sees it, every column from its newest publish
// in the last ten minutes. "due" is yes once the last top balance is more than
// %d days ago, or none is recorded. "push" is on while the push to top balance
// runs, and "push left" is the time before it ends on its own, empty while no
// push runs or the controller's clock is not trusted. "hold left" is the time
// the cells still have to stay at the target, "done" once a hold has completed
// and still stands, and "none" while no hold runs. "at target" says whether
// the newest cell reading meets the target. "read" is how long ago the
// controller published.

import "math"

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))
yes = (v) => if v > 0.5 then "yes" else "no"

""" % CHINS_BALANCE_DAYS + chins_control_newest(
    ["balance_due", "push_active", "push_hours_left", "hold_remaining_s",
     "balance_hold_done", "balance_target_met"]) + """\
    |> map(
        fn: (r) =>
            ({
                read: ago(t: r._time) + " ago",
                balance_due: if exists r.balance_due then yes(v: r.balance_due) else "",
                push_active:
                    if not exists r.push_active then
                        ""
                    else if r.push_active > 0.5 then
                        "on"
                    else
                        "off",
                push_hours_left:
                    if exists r.push_hours_left then
                        string(v: math.round(x: r.push_hours_left * 10.0) / 10.0) + " h"
                    else
                        "",
                hold_remaining_s:
                    if exists r.balance_hold_done and r.balance_hold_done > 0.5 then
                        "done"
                    else if not exists r.hold_remaining_s then
                        ""
                    else if r.hold_remaining_s > 0.0 then
                        string(v: int(v: math.ceil(x: r.hold_remaining_s / 60.0))) + " min"
                    else
                        "none",
                balance_target_met:
                    if exists r.balance_target_met then yes(v: r.balance_target_met) else "",
            }),
    )
"""

CHINS_BALANCE_COLUMNS = [
    ("read", "read"), ("balance_due", "due"), ("push_active", "push"),
    ("push_hours_left", "push left"), ("hold_remaining_s", "hold left"),
    ("balance_target_met", "at target"),
]

PAIR_STATUS = """\
// Whether the packs with no meter of their own carry their share of the
// bank's current, from the controller's newest publish in the last ten
// minutes. "state" is "not carrying load" once they carried under 12% of the
// bank's current over the last 20 minutes, with three quarters of them at 4 A or
// more, and "carrying load" once they carry 20% or more over the last 5. It is empty until the
// controller has decided, and it holds through hours when the bank carries
// less. "share" is the percent they carried over the last 20 minutes of such
// current. "read" is how long ago the controller published.

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))

""" + chins_control_newest(["pair_quiet", "pair_share_pct"]) + """\
    |> map(
        fn: (r) =>
            ({
                read: ago(t: r._time) + " ago",
                pair_quiet:
                    if not exists r.pair_quiet then
                        ""
                    else if r.pair_quiet > 0.5 then
                        "NOT CARRYING LOAD"
                    else
                        "carrying load",
                pair_share_pct:
                    if exists r.pair_share_pct then
                        string(v: int(v: r.pair_share_pct)) + " %"
                    else
                        "",
            }),
    )
"""

PAIR_COLUMNS = [
    ("read", "read"), ("pair_quiet", "Weize pair"),
    ("pair_share_pct", "share"),
]

CHINS_PUSH_ENDS = """\
// When the push to top balance ends on its own, in this browser's time, from
// the controller's newest publish in the last ten minutes. Empty while no push
// runs, or when the controller has not published for ten minutes.
""" + chins_control_newest(["push_active", "push_ends_at"]) + """\
    |> filter(fn: (r) => exists r.push_ends_at)
    |> map(fn: (r) => ({_time: time(v: int(v: r.push_ends_at) * 1000000000)}))
"""

CHINS_HIGHEST_CELL = """\
// The highest cell, from the pack, against the %.2f V top balance needs.

cells = from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms")
    |> filter(fn: (r) => r._field == "cell_max_volts")
    |> aggregateWindow(every: v.windowPeriod, fn: max, createEmpty: false)

highest = cells |> map(fn: (r) => ({r with _field: "highest cell"}))
target = cells |> map(fn: (r) => ({r with _field: "target", _value: %.2f}))

union(tables: [highest, target])
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
""" % (CHINS_TOP_VOLTS, CHINS_TOP_VOLTS)

CHINS_HOLD = """\
// The minutes the cells still have to hold at the top balance target, 0 while
// no hold runs and once one has completed. A hold that starts again goes back
// up to %d hours.
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "control"
                and
                r._field == "hold_remaining_s",
    )
    |> aggregateWindow(every: v.windowPeriod, fn: min, createEmpty: false)
    |> map(fn: (r) => ({r with _value: r._value / 60.0, _field: "hold minutes left"}))
""" % CHINS_HOLD_HOURS

CHINS_PUSH = """\
// 1 while the push to top balance ran for the whole window, and while the
// cells met the top balance target for the whole window.
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "control"
                and
                (r._field == "push_active" or r._field == "balance_target_met"),
    )
    |> aggregateWindow(every: v.windowPeriod, fn: min, createEmpty: false)
    |> map(fn: (r) => ({r with _field: if r._field == "push_active" then "push on" else "cells at target"}))
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
"""

CHINS_BALANCE_NOTE = """\
**Top balance** is the highest cell at %.2f V or more with the spread under
%d mV, held for %d hours without a break. It is due %d days after the last
one. An empty last top balance means none is recorded.

The **push to top balance** holds load back until the pack gets there: the
near cameras keep dawn and dusk only, the far cameras stay off, and the
recorder goes off with the cameras. Start or stop it on the override page,
or with `sudo control balance start`. It ends at top balance, or after five
days.
""" % (CHINS_TOP_VOLTS, CHINS_SPREAD_BELOW_MV, CHINS_HOLD_HOURS,
       CHINS_BALANCE_DAYS)

GREEN, AMBER, RED = "#34BB55", "#FFB94A", "#DC4E58"


def text_threshold(below, at, value):
    """Text colours: `below` under `value`, and `at` from it up."""
    return [{"name": "base", "type": "text", "hex": below, "value": 0},
            {"name": "c", "type": "text", "hex": at, "value": value}]


def chins_time_table(name, text, label):
    """One time, shown in this browser's time zone."""
    chart = table(name, text)
    chart["timeFormat"] = "YYYY-MM-DD HH:mm"
    chart["tableOptions"]["sortBy"] = "_time"
    chart["fieldOptions"] = [{"fieldName": "_time", "displayName": label,
                              "visible": True}]
    return chart


def build_chins():
    cells = [
        (0, 0, 2, 2, single("State of charge",
                            chins_latest("state_of_charge_pct"), "%",
                            colors=SOC_COLORS)),
        (2, 0, 2, 2, single("Pack", chins_latest("pack_volts"), " V", 2)),
        (4, 0, 2, 2, single("Current", chins_latest("pack_amps"), " A", 1)),
        (6, 0, 2, 2, single("Cell spread", chins_latest("cell_spread_volts", "1000.0"),
                            " mV")),
        (8, 0, 2, 2, single("Temperature", chins_latest("temp_1"), " F", 1)),
        (10, 0, 2, 2, single("Cycles", chins_latest("cycles"), "")),
        (0, 2, 12, 2, chins_status_table()),
        (0, 4, 6, 4, xy("Cell voltages", chins_graph("^cell_[0-9]+_volts$"), "V")),
        (6, 4, 6, 4, xy("Cell spread", chins_graph("^cell_spread_volts$", "1000.0"),
                        "mV")),
        (0, 8, 6, 3, xy("Current (positive is charging)", chins_graph("^pack_amps$"),
                        "A")),
        (6, 8, 6, 3, xy("State of charge", chins_graph("^state_of_charge_pct$"), "%")),
        (0, 11, 6, 3, xy("Remaining capacity", chins_graph("^remaining_capacity_ah$"),
                         "Ah")),
        (6, 11, 6, 3, xy("Temperature", chins_graph("^temp_[0-9]+$"), "F")),
        (0, 14, 6, 3, xy("Switches and protection", CHINS_SWITCHES, "")),
        (6, 14, 6, 3, xy("Current by pack (positive is charging)", PACK_CURRENT,
                         "A")),
        (0, 17, 3, 2, chins_time_table("Last top balance", CHINS_LAST_BALANCE,
                                       "last top balance")),
        (3, 17, 3, 2, chins_time_table("Push ends", CHINS_PUSH_ENDS,
                                       "push ends")),
        (6, 17, 6, 2, status_table("Top balance", CHINS_BALANCE_STATUS, "read",
                                   CHINS_BALANCE_COLUMNS)),
        (0, 19, 3, 2, single(
            "Days since top balance",
            chins_control_latest("balance_days_since"), " days", 1,
            colors=text_threshold(GREEN, RED, CHINS_BALANCE_DAYS))),
        (3, 19, 3, 2, single(
            "Highest cell (target %.2f V)" % CHINS_TOP_VOLTS,
            chins_control_latest("balance_cell_max_volts"), " V", 3,
            colors=text_threshold(AMBER, GREEN, CHINS_TOP_VOLTS))),
        (6, 19, 3, 2, single(
            "Cell spread (target under %d mV)" % CHINS_SPREAD_BELOW_MV,
            chins_control_latest("balance_cell_spread_volts", "1000.0"), " mV",
            colors=text_threshold(GREEN, AMBER, CHINS_SPREAD_BELOW_MV))),
        (9, 19, 3, 2, single(
            "Hold left (of %d h)" % CHINS_HOLD_HOURS,
            chins_control_latest("hold_remaining_s", "(1.0 / 60.0)"), " min")),
        (0, 21, 4, 3, xy("Highest cell against the top balance target",
                         CHINS_HIGHEST_CELL, "V")),
        (4, 21, 4, 3, xy("Top balance hold", CHINS_HOLD, "min")),
        (8, 21, 4, 3, xy("Push to top balance", CHINS_PUSH, "")),
        (0, 24, 12, 2, note("About top balance", CHINS_BALANCE_NOTE)),
    ]
    return dashboard(
        "blind1-chins", "Blind1 Chins",
        "The blind's Chins pack, from its own battery management system.",
        cells)


# The blind's charge controller. Its readings are matched by device and not
# by node, so the controller stays on the dashboard whichever node reads it.

def victron(body):
    return """\
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "blind1" and r.device == "mppt")
%s""" % body


def victron_graph(field):
    return victron("""\
    |> filter(fn: (r) => r._field == "%s")
    |> group(columns: ["_field"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
""" % field)


def victron_latest(field):
    return """\
// The newest reading in the last ten minutes. The controller reports every
// thirty seconds, so an empty cell means it stopped, not that it is idle.
from(bucket: "raw")
    |> range(start: -10m)
    |> filter(fn: (r) => r._measurement == "blind1" and r.device == "mppt" and r._field == "%s")
    |> group()
    |> sort(columns: ["_time"])
    |> last()
""" % field


#: VE.Direct error numbers, in words. A number not listed is shown as itself.
VICTRON_ERRORS = [
    (0, "none"), (2, "battery volts too high"), (17, "charger too hot"),
    (18, "charger over current"), (19, "charger current reversed"),
    (20, "bulk time limit reached"), (21, "current sensor fault"),
    (26, "terminals too hot"), (28, "converter fault"),
    (33, "panel volts too high"), (34, "panel current too high"),
    (38, "input off: battery volts too high"),
    (39, "input off: current while switched off"),
    (65, "lost contact with a networked device"),
    (66, "synchronised charging misconfigured"), (67, "BMS connection lost"),
    (68, "network misconfigured"), (116, "calibration data lost"),
    (117, "firmware incompatible"), (119, "settings invalid"),
]

#: The off reason's bits, numbered from 0.
VICTRON_OFF_BITS = [
    "no panel power", "power switch off", "switched off in settings",
    "remote input", "protection", "pay as you go", "BMS",
    "engine shutdown detected", "checking panel volts",
]


def victron_errors():
    chain = "".join('if v == %d then "%s"\n        else ' % (code, words)
                    for code, words in VICTRON_ERRORS)
    return chain + '"error " + string(v: v)'


VICTRON_STATUS = """\
// What the controller says it is doing, newest reading in the last day.
// "read" is how long ago it last reported. Words and numbers are read apart,
// since one stream holding both is a type conflict.

import "strings"

errors = (v) =>
    %s

off = (v) =>
    %s

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))

mppt = (fields) =>
    from(bucket: "raw")
        |> range(start: -1d)
        |> filter(fn: (r) => r._measurement == "blind1" and r.device == "mppt" and r._field =~ fields)

words = mppt(fields: /^(charge_state|tracker)$/)
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
    |> last()
    |> map(
        fn: (r) =>
            ({r with
                _value:
                    if r._value == "mppt_active" then
                        "tracking"
                    else
                        strings.replaceAll(v: r._value, t: "_", u: " "),
            }),
    )

codes = mppt(fields: /^(error|off_reason_code)$/)
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
    |> last()
    |> map(
        fn: (r) =>
            ({r with
                _value:
                    if r._field == "error" then
                        errors(v: int(v: r._value))
                    else if r._value == 0.0 then
                        "none"
                    else
                        off(v: int(v: r._value)),
            }),
    )

states = union(tables: [words |> group(), codes |> group()])

read = states
    |> max(column: "_time")
    |> map(fn: (r) => ({r with _field: "read", _value: ago(t: r._time) + " ago"}))

union(tables: [states, read])
    |> keep(columns: ["_measurement", "_field", "_value"])
    |> pivot(rowKey: ["_measurement"], columnKey: ["_field"], valueColumn: "_value")
"""

VICTRON_STATUS_COLUMNS = [
    ("read", "read"), ("charge_state", "charging"), ("tracker", "tracker"),
    ("error", "error"), ("off_reason_code", "off because"),
]

VICTRON_SETTINGS = """\
// The charge settings the controller reports about itself, newest reading in
// the last day. The battery type shows 255 when the settings are user
// defined and 8 on the lithium preset.
from(bucket: "raw")
    |> range(start: -1d)
    |> filter(fn: (r) => r._measurement == "blind1" and r.device == "mppt" and r._field =~ /^cfg_/)
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
    |> last()
    |> group()
    |> keep(columns: ["_measurement", "_field", "_value"])
    |> pivot(rowKey: ["_measurement"], columnKey: ["_field"], valueColumn: "_value")
"""

VICTRON_SETTINGS_COLUMNS = [
    ("cfg_battery_type", "battery type"),
    ("cfg_absorption_voltage_v", "absorption V"),
    ("cfg_absorption_time_h", "absorption h"),
    ("cfg_float_voltage_v", "float V"),
    ("cfg_equalisation_voltage_v", "equalise V"),
    ("cfg_auto_equalisation", "auto equalise"),
    ("cfg_adaptive_mode", "adaptive"),
    ("cfg_tail_current_a", "tail A"),
    ("cfg_max_charge_a", "max A"),
    ("cfg_rebulk_offset_v", "re-bulk V"),
    ("cfg_temp_compensation_mv_k", "temp comp mV/K"),
    # The last absorption time request the reader handled, and what came of
    # it: 1 written, 0 failed, -1 refused, -2 skipped.
    ("cfg_write_id", "write id"),
    ("cfg_write_result", "write result"),
]

VICTRON_ABSORPTION = """\
// The charger's absorption time as the downstairs controller manages it,
// every column from its newest publish in the last ten minutes. "manager" is
// off while it is switched off. "target" is the time it wants, "charger" the
// time the charger reads, and "in step" whether they agree. "last result" is
// what came of the last request the charger's reader handled. "reason" says
// why the target is what it is, or why the manager does nothing. "request"
// is how long ago the request on file was left. "read" is how long ago the
// controller published.

import "math"

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))
yes = (v) => if v > 0.5 then "yes" else "no"
hours = (v) => string(v: math.round(x: v * 100.0) / 100.0) + " h"

""" + chins_control_newest(
    ["absorption_enabled", "absorption_target_hours",
     "absorption_charger_hours", "absorption_in_sync",
     "absorption_last_result", "absorption_reason",
     "absorption_last_request_age_s"]) + """\
    |> map(
        fn: (r) =>
            ({
                read: ago(t: r._time) + " ago",
                absorption_enabled:
                    if not exists r.absorption_enabled then
                        ""
                    else if r.absorption_enabled > 0.5 then
                        "on"
                    else
                        "off",
                absorption_target_hours:
                    if exists r.absorption_target_hours then hours(v: r.absorption_target_hours) else "",
                absorption_charger_hours:
                    if exists r.absorption_charger_hours then hours(v: r.absorption_charger_hours) else "",
                absorption_in_sync:
                    if exists r.absorption_in_sync then yes(v: r.absorption_in_sync) else "",
                absorption_last_result:
                    if not exists r.absorption_last_result then
                        ""
                    else if r.absorption_last_result == 1.0 then
                        "written"
                    else if r.absorption_last_result == 0.0 then
                        "failed"
                    else if r.absorption_last_result == -1.0 then
                        "refused"
                    else if r.absorption_last_result == -2.0 then
                        "skipped"
                    else
                        string(v: r.absorption_last_result),
                absorption_reason: if exists r.absorption_reason then r.absorption_reason else "",
                absorption_last_request_age_s:
                    if exists r.absorption_last_request_age_s then
                        string(v: int(v: math.floor(x: r.absorption_last_request_age_s / 60.0))) + " min ago"
                    else
                        "",
            }),
    )
"""

VICTRON_ABSORPTION_COLUMNS = [
    ("read", "read"), ("absorption_enabled", "manager"),
    ("absorption_target_hours", "target"),
    ("absorption_charger_hours", "charger"),
    ("absorption_in_sync", "in step"),
    ("absorption_last_result", "last result"),
    ("absorption_reason", "reason"),
    ("absorption_last_request_age_s", "request"),
]

VICTRON_DAILY = """\
// The controller's yield by local day, from its lifetime total, the way the
// daily energy query works out solar_wh. Each day is drawn from its midnight
// to a second before the next.

import "date"
import "timezone"

option location = timezone.location(name: "America/Chicago")

start = date.truncate(t: v.timeRangeStart, unit: 1d)

daily = from(bucket: "raw")
    |> range(start: date.sub(d: 1h, from: start), stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "blind1" and r.device == "mppt" and r._field == "yield_total_kwh")
    |> group()
    |> sort(columns: ["_time"])
    |> difference(nonNegative: true)
    |> filter(fn: (r) => exists r._value and r._time >= start)
    |> map(fn: (r) => ({day: date.truncate(t: r._time, unit: 1d), kwh: r._value}))
    |> group(columns: ["day"])
    |> sum(column: "kwh")
    |> group()

union(
    tables: [
        daily |> map(fn: (r) => ({_time: r.day, _field: "yield", _value: r.kwh})),
        daily |> map(fn: (r) => ({_time: date.sub(d: 1s, from: date.truncate(t: date.add(d: 25h, to: r.day), unit: 1d)), _field: "yield", _value: r.kwh})),
    ],
)
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
"""


def status_table(name, text, row, columns):
    chart = table(name, text)
    chart["timeFormat"] = ""
    chart["tableOptions"]["sortBy"] = row
    chart["fieldOptions"] = [
        {"fieldName": field, "displayName": label, "visible": True}
        for field, label in columns]
    return chart


def build_victron():
    status = VICTRON_STATUS % (victron_errors(), bit_names(VICTRON_OFF_BITS))
    cells = [
        (0, 0, 2, 2, single("Battery", victron_latest("battery_volts"), " V", 2)),
        (2, 0, 2, 2, single("Charge current", victron_latest("battery_amps"), " A", 1)),
        (4, 0, 2, 2, single("Panels", victron_latest("pv_watts"), " W")),
        (6, 0, 2, 2, single("Today", victron_latest("yield_today_kwh"), " kWh", 2)),
        (8, 0, 2, 2, single("Peak today", victron_latest("max_power_today_watts"), " W")),
        (10, 0, 2, 2, single("Yesterday", victron_latest("yield_yesterday_kwh"), " kWh", 2)),
        (0, 2, 12, 2, status_table("Controller status", status, "read",
                                   VICTRON_STATUS_COLUMNS)),
        (0, 4, 12, 2, status_table("Charge settings", VICTRON_SETTINGS,
                                   "cfg_battery_type", VICTRON_SETTINGS_COLUMNS)),
        (0, 6, 12, 2, status_table("Absorption manager", VICTRON_ABSORPTION,
                                   "read", VICTRON_ABSORPTION_COLUMNS)),
        (0, 8, 4, 3, xy("Battery volts", victron_graph("battery_volts"), "V")),
        (4, 8, 4, 3, xy("Charge current", victron_graph("battery_amps"), "A")),
        (8, 8, 4, 3, xy("Charge power", victron_graph("battery_watts"), "W")),
        (0, 11, 4, 3, xy("Panel volts", victron_graph("pv_volts"), "V")),
        (4, 11, 4, 3, xy("Panel current", victron_graph("pv_amps"), "A")),
        (8, 11, 4, 3, xy("Panel power", victron_graph("pv_watts"), "W")),
        (0, 14, 12, 3, xy("Yield by day", VICTRON_DAILY, "kWh")),
    ]
    return dashboard(
        "blind1-victron", "Blind1: Victron",
        "The blind's solar charge controller.", cells)


# The garage's packs are every device on the rack, so a pack added there
# appears with no change here.

def garage_packs(pattern, scale=None):
    convert = ("" if scale is None else
               "    |> map(fn: (r) => ({r with _value: r._value * %s}))\n" % scale)
    return """\
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "garage" and r.location == "rack" and r._field =~ /%s/)
    |> group(columns: ["device", "_field"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
%s""" % (pattern, convert)


#: The pack's protection states in words, in the order and with the codes
#: the driver reads them (monitoring/drivers/abc_bms.py, PROTECTION_STATES).
SOK_PROTECTION = [
    ("COV", "cell over volts"), ("FC", "full"), ("SOCC", "charge high"),
    ("OTC", "too warm to charge"), ("UTC", "too cold to charge"),
    ("BOTC", "board hot, charging"), ("CUV", "cell under volts"),
    ("FD", "empty"), ("SOCD", "charge low"),
    ("OTD", "too warm to discharge"), ("UTD", "too cold to discharge"),
    ("BOTD", "board hot, discharging"), ("SCD", "short circuit"),
    ("OCD", "over current"), ("UVP", "pack under volts"),
    ("OVP", "pack over volts"),
]

SOK_STATUS = """\
// One row per pack, its newest readings in the last thirty days. "read" is
// how long ago the pack last answered, so a pack that stopped stays listed
// with its last values. Alarms names each protection state the pack reports.

import "math"
import "strings"

alarms = (v) =>
    %s

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))

latest = from(bucket: "raw")
    |> range(start: -30d)
    |> filter(
        fn: (r) =>
            r._measurement == "garage" and r.location == "rack"
                and
                r._field =~ /^(state_of_charge_pct|pack_volts|pack_amps|cell_spread_volts|temp_[0-9]+|cycles|charge_mosfet_on|discharge_mosfet_on|heater_on|alarm_flags|commands_unanswered)$/,
    )
    |> last()

states = latest
    |> map(
        fn: (r) =>
            ({r with
                _value:
                    if r._field =~ /mosfet/ then
                        if r._value > 0.5 then "on" else "OFF"
                    else if r._field == "heater_on" then
                        if r._value > 0.5 then "on" else "off"
                    else if r._field == "alarm_flags" then
                        if r._value == 0.0 then "none" else alarms(v: int(v: r._value))
                    else if r._field == "cell_spread_volts" then
                        string(v: int(v: math.round(x: r._value * 1000.0)))
                    else if r._field == "pack_amps" or r._field == "pack_volts" or r._field =~ /^temp_/ then
                        string(v: math.round(x: r._value * 10.0) / 10.0)
                    else
                        string(v: int(v: math.round(x: r._value))),
            }),
    )

read = latest
    |> group(columns: ["device"])
    |> max(column: "_time")
    |> map(fn: (r) => ({r with _field: "read", _value: ago(t: r._time) + " ago"}))

union(tables: [states |> group(), read |> group()])
    |> keep(columns: ["device", "_field", "_value"])
    |> pivot(rowKey: ["device"], columnKey: ["_field"], valueColumn: "_value")
    |> sort(columns: ["device"])
"""

SOK_STATUS_COLUMNS = [
    ("device", "pack"), ("read", "read"), ("state_of_charge_pct", "charge %"),
    ("pack_volts", "volts"), ("pack_amps", "amps"),
    ("cell_spread_volts", "spread mV"), ("temp_1", "temp 1 F"),
    ("temp_2", "temp 2 F"), ("cycles", "cycles"),
    ("charge_mosfet_on", "charging"), ("discharge_mosfet_on", "discharging"),
    ("heater_on", "heater"), ("alarm_flags", "alarms"),
    ("commands_unanswered", "unanswered"),
]


def build_sok():
    status = SOK_STATUS % bit_names([words for _code, words in SOK_PROTECTION])
    cells = [
        (0, 0, 12, 3, status_table("Pack status", status, "device",
                                   SOK_STATUS_COLUMNS)),
        (0, 3, 6, 3, xy("State of charge", garage_packs("^state_of_charge_pct$"), "%")),
        (6, 3, 6, 3, xy("Current (positive is charging)", garage_packs("^pack_amps$"),
                        "A")),
        (0, 6, 6, 3, xy("Lowest and highest cell",
                        garage_packs("^cell_(min|max)_volts$"), "V")),
        (6, 6, 6, 3, xy("Cell spread", garage_packs("^cell_spread_volts$", "1000.0"),
                        "mV")),
        (0, 9, 6, 3, xy("Temperature", garage_packs("^temp_[0-9]+$"), "F")),
        (6, 9, 6, 3, xy("Pack volts", garage_packs("^pack_volts$"), "V")),
    ]
    return dashboard(
        "garage-sok", "Garage - SOK",
        "The garage's packs, from their own battery management systems.",
        cells)


def inverter_graph(pattern):
    return """\
from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(fn: (r) => r._measurement == "garage" and r.device == "inverter" and r._field =~ /%s/)
    |> group(columns: ["_field"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
""" % pattern


INVERTER_STATUS = """\
// The inverter's newest readings in the last thirty days. "read" is how long
// ago it last gave a reading, "answering" whether its newest poll got one,
// and "last error" the newest failure with how long ago it was. Words and
// numbers are read apart, since one stream holding both is a type conflict.

import "math"

ago = (t) => string(v: duration(v: (int(v: now()) - int(v: t)) / 1000000000 * 1000000000))

inverter = (fields) =>
    from(bucket: "raw")
        |> range(start: -30d)
        |> filter(fn: (r) => r._measurement == "garage" and r.device == "inverter" and r._field =~ fields)

latest = inverter(fields: /^(ok|ac_out_volts|ac_out_hz|load_watts|pv_watts|battery_volts|battery_watts)$/)
    |> last()

states = latest
    |> map(
        fn: (r) =>
            ({r with
                _value:
                    if r._field == "ok" then
                        if r._value > 0.5 then "yes" else "NO"
                    else if r._field == "ac_out_hz" or r._field == "battery_volts" then
                        string(v: math.round(x: r._value * 10.0) / 10.0)
                    else
                        string(v: int(v: math.round(x: r._value))),
            }),
    )

failed = inverter(fields: /^error_message$/)
    |> last()
    |> map(fn: (r) => ({r with _value: string(v: r._value) + " (" + ago(t: r._time) + " ago)"}))

read = latest
    |> filter(fn: (r) => r._field != "ok")
    |> group()
    |> max(column: "_time")
    |> map(fn: (r) => ({r with _field: "read", _value: ago(t: r._time) + " ago"}))

union(tables: [states |> group(), failed |> group(), read])
    |> keep(columns: ["_measurement", "_field", "_value"])
    |> pivot(rowKey: ["_measurement"], columnKey: ["_field"], valueColumn: "_value")
"""

INVERTER_STATUS_COLUMNS = [
    ("read", "read"), ("ok", "answering"), ("ac_out_volts", "AC volts"),
    ("ac_out_hz", "AC Hz"), ("load_watts", "load W"), ("pv_watts", "panels W"),
    ("battery_volts", "battery V"), ("battery_watts", "battery W"),
    ("error_message", "last error"),
]


def build_inverter():
    cells = [
        (0, 0, 12, 2, status_table("Inverter status", INVERTER_STATUS, "read",
                                   INVERTER_STATUS_COLUMNS)),
        (0, 2, 6, 3, xy("Power (battery positive is charging)",
                        inverter_graph("^(load_watts|pv_watts|battery_watts)$"), "W")),
        (6, 2, 6, 3, xy("Battery current (positive is charging)",
                        inverter_graph("^battery_amps$"), "A")),
        (0, 5, 4, 3, xy("AC out volts", inverter_graph("^ac_out_volts$"), "V")),
        (4, 5, 4, 3, xy("AC out frequency", inverter_graph("^ac_out_hz$"), "Hz")),
        (8, 5, 4, 3, xy("Battery volts", inverter_graph("^battery_volts$"), "V")),
        (0, 8, 6, 3, xy("Panel volts", inverter_graph("^pv_volts$"), "V")),
        (6, 8, 6, 3, xy("Panel current", inverter_graph("^pv_amps$"), "A")),
    ]
    return dashboard(
        "garage-charge-inverter", "Garage - Charge/Inverter",
        "The garage's inverter and charger.", cells)


# The generator. No meter sits on its output, so its charge is worked out as
# what comes into the bank through the shunt beyond what the charge
# controller made. That is a floor: power the generator gives the loads
# directly is in no meter.

#: Charge beyond solar, in watts, at or above which the generator counts as
#: running.
GENERATOR_RUNNING_W = 150.0

#: Once the bank is full the charge tapers to almost nothing while the
#: generator still holds the bank up. With the charge controller making less
#: than GENERATOR_DARK_W, a bank at or above GENERATOR_HOLD_V that still takes
#: some charge beyond what the controller made is on a charger, so the
#: generator counts as running. The charge beyond solar is what keeps the
#: controller itself out: holding a full bank in float under a small load, it
#: makes under GENERATOR_DARK_W at that voltage too, but then all of the
#: bank's charge is its own.
GENERATOR_DARK_W = 50.0
GENERATOR_HOLD_V = 13.8

#: Minutes of stopped between two running windows that still make one run.
GENERATOR_RUN_GAP_MIN = 30

#: The balance test: the highest cell at least this many volts and every cell
#: within this many volts of the others, averaged over ten minutes.
TOP_BALANCE_CELL_V = 3.45
TOP_BALANCE_SPREAD_V = 0.03


def generator_charge(start, stop, window, cells=False):
    """Flux that works out the generator's charge, as the table `charge`.

    `charge` has one row per window of `window` (a Flux duration, as text),
    with _time, watts, amps, volts, solar and running. A window missing the
    shunt or the controller is left out. With `cells`, each row also has the
    Chins pack's highest cell and spread over the window, and `has_cells`
    says whether the pack answered in it.
    """
    pack = """\
cells = node(device: "bms")
    |> filter(fn: (r) => r._field == "cell_max_volts" or r._field == "cell_spread_volts")
    |> group(columns: ["_field"])
    |> keep(columns: ["_time", "_field", "_value"])
    |> aggregateWindow(every: %(window)s, fn: mean, createEmpty: false)

""" % {"window": window} if cells else ""
    return """\
node = (device) =>
    from(bucket: "raw")
        |> range(start: %(start)s, stop: %(stop)s)
        |> filter(
            fn: (r) => r._measurement == "blind1" and r.node == "downstairs" and r.device == device,
        )

// Charge only, reading by reading, then averaged: a window that held both
// charge and discharge would otherwise net them.
bank = node(device: "shunt")
    |> filter(fn: (r) => r._field == "shunt_volts" or r._field == "shunt_amps")
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.shunt_volts and exists r.shunt_amps)

into = bank
    |> map(fn: (r) => ({_time: r._time, _field: "into", _value: if r.shunt_volts * r.shunt_amps > 0.0 then r.shunt_volts * r.shunt_amps else 0.0}))
    |> group(columns: ["_field"])
    |> aggregateWindow(every: %(window)s, fn: mean, createEmpty: false)

volts = bank
    |> map(fn: (r) => ({_time: r._time, _field: "volts", _value: r.shunt_volts}))
    |> group(columns: ["_field"])
    |> aggregateWindow(every: %(window)s, fn: mean, createEmpty: false)

solar = node(device: "mppt")
    |> filter(fn: (r) => r._field == "battery_watts")
    |> group(columns: ["_field"])
    |> keep(columns: ["_time", "_field", "_value"])
    |> aggregateWindow(every: %(window)s, fn: mean, createEmpty: false)

%(pack)scharge = union(tables: [into, volts, solar%(more)s])
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.into and exists r.volts and exists r.battery_watts)
    |> map(
        fn: (r) => {
            beyond = r.into - r.battery_watts
            watts = if beyond > 0.0 then beyond else 0.0

            return {_time: r._time, watts: watts, amps: watts / r.volts, volts: r.volts, solar: r.battery_watts,
                running: watts >= %(running)s or (watts > 0.0 and r.battery_watts < %(dark)s and r.volts >= %(hold)s),%(cell_columns)s
            }
        },
    )
""" % {"start": start, "stop": stop, "window": window,
       "running": GENERATOR_RUNNING_W, "dark": GENERATOR_DARK_W,
       "hold": GENERATOR_HOLD_V, "pack": pack,
       "more": ", cells" if cells else "",
       "cell_columns": """
                has_cells: exists r.cell_max_volts and exists r.cell_spread_volts,
                cell_max: if exists r.cell_max_volts then r.cell_max_volts else 0.0,
                spread: if exists r.cell_spread_volts then r.cell_spread_volts else 0.0,""" if cells else ""}


def generator_graph(columns):
    """A graph of `columns`, a list of (label, charge column)."""
    series = ["charge |> map(fn: (r) => ({_time: r._time, _field: \"%s\", "
              "_value: r.%s}))" % pair for pair in columns]
    if len(series) == 1:
        tail = series[0]
    else:
        tail = "union(\n    tables: [\n        %s,\n    ],\n)" % (
            ",\n        ".join(series))
    return """\
// The generator's charge is what comes into the bank beyond what the charge
// controller made. A window missing the shunt or the controller is left out.

w = if int(v: v.windowPeriod) < int(v: 5m) then 5m else v.windowPeriod

%s
%s
    |> group(columns: ["_field"])
    |> sort(columns: ["_time"])
""" % (generator_charge("v.timeRangeStart", "v.timeRangeStop", "w"), tail)


GENERATOR_WATTS = generator_graph([("generator, charge beyond solar", "watts"),
                                   ("solar", "solar")])
GENERATOR_AMPS = generator_graph([("generator, charge beyond solar", "amps")])

GENERATOR_VOLTS = """\
// The bank at the shunt, the Chins at its own terminals and the charge
// controller at its battery terminals. The generator stopping shows as the
// step down.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs"
                and
                (r.device == "shunt" and r._field == "shunt_volts" or r.device == "bms" and r._field == "pack_volts" or r.device == "mppt" and r._field == "battery_volts"),
    )
    |> group(columns: ["device"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
    |> map(fn: (r) => ({_time: r._time, _value: r._value, _field: if r.device == "shunt" then "bank (shunt)" else if r.device == "bms" then "Chins" else "Victron"}))
    |> group(columns: ["_field"])
"""

GENERATOR_TEMPERATURE = """\
// The two boxes and the outdoor sensor, in degrees Fahrenheit.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r._field == "temp"
                and
                (r.device == "box" or r.device == "outdoor_temp"),
    )
    |> group(columns: ["node", "device"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
    |> map(fn: (r) => ({_time: r._time, _value: r._value, _field: if r.device == "outdoor_temp" then "outdoors" else r.node + " box"}))
    |> group(columns: ["_field"])
"""

GENERATOR_HUMIDITY = """\
// The two boxes' humidity, in percent.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r._field == "humidity" and r.device == "box",
    )
    |> group(columns: ["node"])
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
    |> map(fn: (r) => ({_time: r._time, _value: r._value, _field: r.node + " box"}))
    |> group(columns: ["_field"])
"""

GENERATOR_CELL_SPREAD = """\
// The Chins pack's spread between its highest and lowest cell, in millivolts.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms"
                and
                r._field == "cell_spread_volts",
    )
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
    |> map(fn: (r) => ({r with _value: r._value * 1000.0}))
    |> group(columns: ["_field"])
"""

GENERATOR_HIGHEST_CELL = """\
// The Chins pack's highest cell. The pack opens its charge switch when a cell
// reaches about 3.63 V and closes it again near 3.50 V.

from(bucket: "raw")
    |> range(start: v.timeRangeStart, stop: v.timeRangeStop)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "bms"
                and
                (r._field == "cell_max_volts" or r._field == "cell_min_volts"),
    )
    |> aggregateWindow(every: v.windowPeriod, fn: mean, createEmpty: false)
    |> map(fn: (r) => ({r with _field: if r._field == "cell_max_volts" then "highest cell" else "lowest cell"}))
    |> group(columns: ["_field"])
"""

GENERATOR_NOW = """\
// The generator's charge in the newest five-minute window within the last
// half hour. Empty when the shunt or the controller has not answered.

""" + generator_charge("-30m", "now()", "5m") + """
charge
    |> sort(columns: ["_time"])
    |> last(column: "_time")
    |> map(fn: (r) => ({_value: r.watts}))
"""

GENERATOR_HOURS = """\
// Hours the generator ran in the dashboard's range, in whole five-minute
// windows. A window counts as running with at least %(w)d W of charge beyond
// solar, or with the charge controller under %(d)d W, the bank at %(h).1f V
// or more and some charge beyond solar, which is a charger holding a full
// bank.

""" % {"w": GENERATOR_RUNNING_W, "d": GENERATOR_DARK_W, "h": GENERATOR_HOLD_V} + generator_charge(
    "v.timeRangeStart", "v.timeRangeStop", "5m") + """
charge
    |> filter(fn: (r) => r.running)
    |> group()
    |> count(column: "watts")
    |> map(fn: (r) => ({_value: float(v: r.watts) * 5.0 / 60.0}))
"""

GENERATOR_KWH = """\
// Energy the generator put into the bank in the dashboard's range, at least:
// the charge beyond solar in the windows that count as running, the windows
// the hours count. Charge beyond solar outside them is the two meters
// differing, not the generator.

""" + generator_charge("v.timeRangeStart", "v.timeRangeStop", "5m") + """
charge
    |> filter(fn: (r) => r.running)
    |> group()
    |> sum(column: "watts")
    |> map(fn: (r) => ({_value: r.watts * 5.0 / 60.0 / 1000.0}))
"""

GENERATOR_LAST_RAN = """\
// How long since the generator last ran, looking back thirty days. A
// five-minute window counts as running with at least %(w)d W of charge beyond
// solar, or with the charge controller under %(d)d W, the bank at %(h).1f V
// or more and some charge beyond solar, which is a charger holding a full
// bank.

import "math"

""" % {"w": GENERATOR_RUNNING_W, "d": GENERATOR_DARK_W, "h": GENERATOR_HOLD_V} + generator_charge("-30d", "now()", "5m") + """
found = charge
    |> filter(fn: (r) => r.running)
    |> group()
    |> max(column: "_time")
    |> map(
        fn: (r) => {
            hours = float(v: int(v: now()) - int(v: r._time)) / 3600000000000.0

            return {rank: 1, _value: if hours < 48.0 then string(v: int(v: math.round(x: hours))) + " h ago" else string(v: int(v: math.round(x: hours / 24.0))) + " days ago"}
        },
    )

none = array.from(rows: [{rank: 0, _value: "not in 30 days"}])

union(tables: [found, none])
    |> group()
    |> sort(columns: ["rank"], desc: true)
    |> limit(n: 1)
    |> keep(columns: ["_value"])
"""
GENERATOR_LAST_RAN = GENERATOR_LAST_RAN.replace('import "math"\n', 'import "array"\nimport "math"\n', 1)

GENERATOR_RUNS = """\
// One row per run in the dashboard's range. A run is five-minute windows that
// count as running, joined when under %(gap)d minutes separate them. A window
// counts with at least %(w)d W of charge beyond solar, or with the charge
// controller under %(d)d W, the bank at %(h).1f V or more and some charge
// beyond solar, which is a charger holding a full bank. Hours counts whole
// windows. kWh is a floor, as
// the charge is.
//
// Each window is also placed by the Chins pack's cells: charging while its
// highest cell is under %(c).2f V, balancing at the top while the highest cell
// is %(c).2f V or more and the cells are over %(mv).0f mV apart, and after the
// balance once they are within %(mv).0f mV. A window the pack did not answer
// in is in none of the three, so they can add to less than the hours.

import "array"

""" % {"w": GENERATOR_RUNNING_W, "gap": GENERATOR_RUN_GAP_MIN,
       "d": GENERATOR_DARK_W, "h": GENERATOR_HOLD_V,
       "c": TOP_BALANCE_CELL_V, "mv": TOP_BALANCE_SPREAD_V * 1000.0
       } + generator_charge(
    "v.timeRangeStart", "v.timeRangeStop", "5m", cells=True) + """
// A row before all others, so that the first window of the first run sees a
// long gap before it. The step that measures the gaps drops this row.
lead = array.from(rows: [{_time: time(v: 0), watts: 0.0, amps: 0.0, volts: 0.0, solar: 0.0, running: true, has_cells: false, cell_max: 0.0, spread: 0.0}])

union(tables: [lead, charge |> filter(fn: (r) => r.running) |> group()])
    |> group()
    |> sort(columns: ["_time"])
    |> elapsed(unit: 1m)
    |> map(fn: (r) => ({r with run: if r.elapsed > %(gap)d then 1 else 0}))
    |> cumulativeSum(columns: ["run"])
    |> group(columns: ["run"])
    |> reduce(
        fn: (r, accumulator) =>
            ({
                begin: if r._time < accumulator.begin then r._time else accumulator.begin,
                end: if r._time > accumulator.end then r._time else accumulator.end,
                windows: accumulator.windows + 1.0,
                charging: accumulator.charging + (if r.has_cells and r.cell_max < %(top)s then 1.0 else 0.0),
                balancing: accumulator.balancing + (if r.has_cells and r.cell_max >= %(top)s and r.spread > %(spread)s then 1.0 else 0.0),
                after: accumulator.after + (if r.has_cells and r.cell_max >= %(top)s and r.spread <= %(spread)s then 1.0 else 0.0),
                kwh: accumulator.kwh + r.watts * 5.0 / 60.0 / 1000.0,
                peak_amps: if r.amps > accumulator.peak_amps then r.amps else accumulator.peak_amps,
                peak_volts: if r.volts > accumulator.peak_volts then r.volts else accumulator.peak_volts,
            }),
        identity: {begin: 2200-01-01T00:00:00Z, end: 1970-01-01T00:00:00Z, windows: 0.0, charging: 0.0, balancing: 0.0, after: 0.0, kwh: 0.0, peak_amps: 0.0, peak_volts: 0.0},
    )
    |> map(fn: (r) => ({started: r.begin, stopped: r.end, hours: r.windows * 5.0 / 60.0, charging_hours: r.charging * 5.0 / 60.0, balancing_hours: r.balancing * 5.0 / 60.0, after_hours: r.after * 5.0 / 60.0, kwh: r.kwh, peak_amps: r.peak_amps, peak_volts: r.peak_volts}))
    |> group()
    |> sort(columns: ["started"], desc: true)
""" % {"gap": GENERATOR_RUN_GAP_MIN, "top": TOP_BALANCE_CELL_V,
       "spread": TOP_BALANCE_SPREAD_V}

GENERATOR_RUNS_COLUMNS = [
    ("started", "started"), ("stopped", "last window"), ("hours", "hours"),
    ("charging_hours", "charging, cells under top h"),
    ("balancing_hours", "top balancing h"),
    ("after_hours", "after balance h"),
    ("kwh", "kWh, at least"), ("peak_amps", "peak A"),
    ("peak_volts", "peak bank V"),
]

GENERATOR_BALANCE = """\
// How long since the Chins pack was balanced at the top: its highest cell at
// %(c).2f V or more with every cell within %(mv).0f mV of the others, in a
// ten-minute average. Looks back a year, as far as the readings are kept.
// Below the top the cells sit close together on the flat part of their curve,
// so a small spread there says nothing.

import "array"
import "math"

cells = from(bucket: "raw")
    |> range(start: -365d)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.device == "bms"
                and
                (r._field == "cell_max_volts" or r._field == "cell_spread_volts"),
    )
    |> group(columns: ["_field"])
    |> aggregateWindow(every: 10m, fn: mean, createEmpty: false)
    |> group()
    |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
    |> filter(fn: (r) => exists r.cell_max_volts and exists r.cell_spread_volts)

found = cells
    |> filter(fn: (r) => r.cell_max_volts >= %(c)s and r.cell_spread_volts <= %(s)s)
    |> group()
    |> max(column: "_time")
    |> map(
        fn: (r) => {
            hours = float(v: int(v: now()) - int(v: r._time)) / 3600000000000.0

            return {rank: 1, _value: if hours < 48.0 then string(v: int(v: math.round(x: hours))) + " h ago" else string(v: int(v: math.round(x: hours / 24.0))) + " days ago"}
        },
    )

none = array.from(rows: [{rank: 0, _value: "not in the stored year"}])

union(tables: [found, none])
    |> group()
    |> sort(columns: ["rank"], desc: true)
    |> limit(n: 1)
    |> keep(columns: ["_value"])
""" % {"c": TOP_BALANCE_CELL_V, "s": TOP_BALANCE_SPREAD_V,
       "mv": TOP_BALANCE_SPREAD_V * 1000.0}

GENERATOR_BUS_NOW = """\
// The newest shunt reading in the last hour. Empty when the shunt has not
// answered for an hour.
from(bucket: "raw")
    |> range(start: -1h)
    |> filter(
        fn: (r) =>
            r._measurement == "blind1" and r.node == "downstairs" and r.device == "shunt"
                and
                r._field == "shunt_volts",
    )
    |> last()
"""

GENERATOR_NOTE = """\
The generator has no meter of its own. Its charge here is what comes into \
the bank through the shunt beyond what the charge controller made, averaged \
over five minutes. It is a floor: power the generator gives the loads \
directly is in no meter, and any other charger on the bank is counted with \
it. A window counts as running with at least %(w)d W of charge beyond \
solar. Once the bank is full the charge tapers to almost nothing while the \
generator still holds the bank up, so a window also counts when the charge \
controller makes under %(d)d W and the bank is at %(h).1f V or more, as long \
as some charge comes in beyond solar. That last part keeps out the charge \
controller holding a full bank on its own under a small load. The energy \
figure sums only the windows that count as running. The \
bank voltage is the clearest sign of the generator stopping, as it steps \
down when the charge ends.

A run is joined when under %(gap)d minutes separate its windows. The \
table splits each run by the Chins pack's cells: charging while its highest \
cell is under %(c).2f V, balancing at the top while the highest cell is \
%(c).2f V or more and the cells are over %(mv).0f mV apart, and after the \
balance once they are within %(mv).0f mV. A window the pack did not answer \
in is in none of the three.

**Top balance** means the highest cell at %(c).2f V or more with every cell \
within %(mv).0f mV of the others. The Chins pack's own full-charge figure is \
not used, since it can declare full while the cells are apart. The time \
since is looked up over the last year, as far as the readings go back.

**Temperature** is of the boxes the two Pis sit in, so the generator running \
nearby shows as a rise. The outdoor sensor is on the upstairs node.\
""" % {"w": GENERATOR_RUNNING_W, "gap": GENERATOR_RUN_GAP_MIN,
       "d": GENERATOR_DARK_W, "h": GENERATOR_HOLD_V,
       "c": TOP_BALANCE_CELL_V, "mv": TOP_BALANCE_SPREAD_V * 1000.0}


def generator_runs_table():
    chart = table("Runs", GENERATOR_RUNS)
    chart["tableOptions"]["sortBy"] = "started"
    chart["timeFormat"] = "YYYY-MM-DD HH:mm"
    chart["decimalPlaces"] = 1
    chart["fieldOptions"] = [
        {"fieldName": field, "displayName": name, "visible": True}
        for field, name in GENERATOR_RUNS_COLUMNS]
    return chart


def build_generator():
    cells = [
        (0, 0, 2, 2, single("Generator, now", GENERATOR_NOW, " W")),
        (2, 0, 2, 2, single("Bank volts, now", GENERATOR_BUS_NOW, " V", 2)),
        (4, 0, 2, 2, single("Ran in range", GENERATOR_HOURS, " h", 1)),
        (6, 0, 2, 2, single("Energy in range, at least", GENERATOR_KWH, " kWh", 1)),
        (8, 0, 2, 2, single("Last ran", GENERATOR_LAST_RAN, "")),
        (10, 0, 2, 2, single("Since the Chins was balanced at the top",
                             GENERATOR_BALANCE, "")),
        (0, 2, 6, 4, xy("Generator charge, watts", GENERATOR_WATTS, "W")),
        (6, 2, 6, 4, xy("Generator charge, amps", GENERATOR_AMPS, "A")),
        (0, 6, 6, 4, xy("Bank volts", GENERATOR_VOLTS, "V")),
        (6, 6, 6, 4, xy("Temperature", GENERATOR_TEMPERATURE, "F")),
        (0, 10, 6, 3, xy("Humidity", GENERATOR_HUMIDITY, "%")),
        (6, 10, 6, 3, xy("Current by pack (positive is charging)", PACK_CURRENT,
                         "A")),
        (0, 13, 6, 3, xy("Switches and protection", CHINS_SWITCHES, "")),
        (6, 13, 6, 3, xy("State of charge", SOC, "%")),
        (0, 16, 6, 3, xy("Cell spread", GENERATOR_CELL_SPREAD, "mV")),
        (6, 16, 6, 3, xy("Highest and lowest cell", GENERATOR_HIGHEST_CELL, "V")),
        (0, 19, 12, 5, generator_runs_table()),
        (0, 24, 12, 4, note("How the generator is measured", GENERATOR_NOTE)),
    ]
    return dashboard(
        "blind1-generator", "Blind generator",
        "The generator's charge, the bank's voltage, the boxes' temperature "
        "and the Chins pack's balance, for a generator run at the blind.",
        cells)


def main(argv):
    outputs = [(OUT, build()), (HEALTH_OUT, build_health()),
               (CHINS_OUT, build_chins()), (VICTRON_OUT, build_victron()),
               (SOK_OUT, build_sok()), (INVERTER_OUT, build_inverter()),
               (GENERATOR_OUT, build_generator())]
    if argv[1:] == ["--check"]:
        stale = [path for path, template in outputs
                 if not path.exists()
                 or path.read_text() != json.dumps(template, indent=2) + "\n"]
        for path in stale:
            print("%s is out of date; run %s" % (path, __file__), file=sys.stderr)
        return 1 if stale else 0
    if argv[1:]:
        print("usage: %s [--check]" % argv[0], file=sys.stderr)
        return 2
    for path, template in outputs:
        path.write_text(json.dumps(template, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

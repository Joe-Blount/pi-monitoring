"""Reading a control block, and refusing one that cannot be trusted.

The node file is edited by hand, on a laptop, about a machine an hour away,
and often while standing next to different hardware. So everything here
refuses rather than defaults. A control block that is wrong in a way this
cannot see is a relay doing the opposite of what somebody meant, discovered
weeks later from a gap in the data.

The rule throughout: a key nobody recognises is an error, not a comment. A
typo in a threshold name silently leaves the default in place, the load
behaves as though the line was never written, and the file reads as though it
was. A load type nobody recognises fails the same way and is worse: the type
yields no loads at all, so every test about that load passes by finding
nothing to check.
"""

import datetime
import math
import os

from ..duration import DurationError
from ..duration import seconds as _seconds
from . import absorption, alerts, balance, files, levels, override, relay, runway

#: Load types a controller will drive. Anything else declared is refused at
#: load time rather than skipped at run time, because a load the file says is
#: enabled and nothing drives is indistinguishable from one that works.
DRIVEN_TYPES = ("dc_branch", "cpu_fan", "vent_fan", "battery_heating",
                "sequenced_ac")

#: Declared, specified, and deliberately not driven yet. An enabled load of
#: one of these types is refused.
DEFERRED_TYPES = ()

SCHEDULE_TYPES = ("clock", "solar", "never")

#: Events a solar window may be measured from.
SOLAR_EVENTS = ("sunrise", "sunset")

#: Keys a ladder load may carry. Deliberately only the ones something reads.
#:
#: `readback` and `on_stale_data` are specified in the node files and nothing
#: acts on either yet, so they are absent here and a load carrying one is
#: refused. Accepting a key nobody reads is the exact failure this module
#: exists to prevent: the line sits in the file looking like it is in force.
#: They go back in alongside the code that honours them.
LOAD_KEYS = {"type", "enabled", "control_pin", "polarity",
             "shed_ladder", "min_run", "min_off", "auto_off"}

#: Keys of a load's auto_off block: the loads it follows, how long they must
#: stay off for it to act, and how long after they go off and before they
#: return it switches.
AUTO_OFF_KEYS = {"follows", "min_gap", "lead"}

#: Keys a CPU fan may carry. Its own set, because it shares nothing with a
#: ladder but the relay and the timers.
CPU_FAN_KEYS = {"type", "enabled", "control_pin", "polarity", "source",
                "stale_after", "run_above_f", "stop_below_f", "min_run",
                "min_off"}

#: Keys a vent fan may carry. It compares two sensors and waits out a dwell in
#: each direction, so it shares only the relay and the timers with the others.
VENT_FAN_KEYS = {"type", "enabled", "control_pin", "polarity", "on_stale_data",
                 "inside", "outside", "stale_after", "run_if_all",
                 "stop_if_any", "run_dwell", "stop_dwell", "min_run",
                 "min_off", "readback"}
VENT_RUN_KEYS = {"inside_above_f", "outside_cooler_by_f"}
VENT_STOP_KEYS = {"inside_below_f", "outside_cooler_by_less_than_f",
                  "outside_below_f"}

#: Keys a battery heater may carry. Its blocks are the ones the node files have
#: always specified, plus an optional preheat before sunrise.
HEATER_KEYS = {"type", "enabled", "control_pin", "polarity", "on_stale_data",
               "temperature", "heat_if_all", "stop_if_any", "heat_dwell",
               "stop_dwell", "min_run", "min_off", "require_production",
               "limits", "preheat", "charge_floor", "readback"}
HEATER_TEMPERATURE_KEYS = {"sources", "fallback_sources", "max_disagreement_f",
                           "stale_after"}
HEATER_START_KEYS = {"coldest_below_f"}
HEATER_STOP_KEYS = {"coldest_above_f", "any_sensor_above_f"}
HEATER_PRODUCTION_KEYS = {"enabled", "source", "above_volts", "stale_after"}
HEATER_LIMIT_KEYS = {"max_run_per_day", "cooldown"}
PREHEAT_KEYS = {"enabled", "lead", "soc", "soc_above_pct", "forecast"}
PREHEAT_SOC_KEYS = {"sources", "stale_after"}
CHARGE_FLOOR_KEYS = {"sources", "below_pct", "stale_after"}
PREHEAT_FORECAST_KEYS = {"source", "above_wm2", "stale_after"}

#: Answers a heater may give for a temperature it cannot read. No default, since
#: they suit different hardware and the file has to say which it has.
HEATER_ON_STALE = ("fallback", "deny")

#: Seconds in a day, for the limits measured against one.
DAY_SECONDS = 86400.0

#: Keys the control block itself may carry. Owned by the loop rather than by
#: a load, and listed so a misspelled loop_interval is refused rather than
#: silently leaving the default in place.
#:
#: There is deliberately no key for where the loop's state goes. It belongs
#: in tmpfs and nowhere else, and the reason is in two halves. It is rewritten
#: every pass, so on the card it is thousands of fsynced writes a day on a
#: machine whose card is the one part with no spare. And it would buy nothing,
#: because the state carries the boot identity and a reader discards state
#: from a previous boot: the monotonic stamps inside are from a clock that has
#: since restarted at zero, so keeping them would hold a dwell for as long as
#: the machine had previously been up. A path here could only move the writes
#: onto the card in exchange for state that is thrown away on arrival.
CONTROL_KEYS = {"absorption", "alerts", "balance", "enabled", "guard", "loads",
                "loop_interval", "meter", "pair_watch", "resync",
                "relay_trigger", "runway", "spare_pins"}

#: Keys this module answers for itself, with the reason an operator needs.
#:
#: Each one names something a node file may not decide. Refused rather than
#: ignored, and named rather than left to the general unknown-key message,
#: because somebody reading that message would go looking for a typo in a key
#: they spelled correctly.
RETIRED_CONTROL_KEYS = {
    "publish_as": "the controller's decisions reach the database through a "
                  "device declared like any other, so the tags they carry "
                  "belong on that device. Declare a device with driver: "
                  "control and move these tags to its tags block",
    "state_file": "the loop's state is held in tmpfs so it never reaches the "
                  "card, and it is discarded on reboot in any case because "
                  "its timers are measured on a clock that restarts at zero. "
                  "Remove the line",
    "clock": "what an untrusted clock does is fixed rather than chosen. "
             "Tiers whose schedule needs the time are suspended, tiers that "
             "never run still apply, the floor still applies, and a force-on "
             "is ignored until the clock can be trusted. Remove the block",
}
LADDER_KEYS = {"source", "stale_after", "release_margin_pct",
               "enter_after_readings", "restore_dwell", "floor", "tiers"}
FLOOR_KEYS = {"sources"}
FLOOR_SOURCE_KEYS = {"device", "field", "shed_below", "restore_above",
                     "fallback"}
SOURCE_KEYS = {"device", "field"}

#: The keys of a control block's meter. See monitoring/control/meter.py.
METER_KEYS = {"shunt", "charge", "wired_around", "state_file"}

#: The keys of a control block's runway. See monitoring/control/runway.py.
RUNWAY_KEYS = {"forecast", "sources", "panel_wh_per_wh_m2",
               "panel_loss_wh_per_day", "volts",
               "floor_pct", "margin_pct", "stale_after", "charge_stale_after"}
RUNWAY_SOURCES = ("pack_soc", "shunt_soc")

#: The keys of a control block's resync. See monitoring/control/resync.py.
RESYNC_KEYS = {"sources", "volts_above", "amps_within", "pack_soc_at_least",
               "shunt_soc_below", "hold", "stale_after", "ceiling_margin_pct",
               "clamp", "sync", "spread_below"}
CLAMP_KEYS = {"request_file", "retry"}
SYNC_KEYS = CLAMP_KEYS
RESYNC_SOURCES = ("shunt_soc", "shunt_volts", "shunt_amps", "pack_soc")
#: A source that may also be named, with `spread_below`: the monitored pack's
#: cell voltage spread, so that a pack with unbalanced cells is not taken for
#: full. See monitoring/control/resync.py.
RESYNC_OPTIONAL_SOURCES = ("cell_spread",)

#: The keys of a control block's guard. See monitoring/control/guard.py.
GUARD_KEYS = {"sources", "stale_after", "limit_below_pct", "block_below_pct",
              "rearm_pct", "brief", "brief_cooldown", "max_duration",
              "max_shed_duration"}
GUARD_SOURCES = ("pack_soc", "shunt_soc")

#: The keys of a control block's balance, and of its push. See
#: monitoring/control/balance.py.
BALANCE_KEYS = {"sources", "top_volts", "spread_below", "hold", "stale_after",
                "push"}
BALANCE_SOURCES = ("cell_max", "cell_spread")
PUSH_KEYS = {"longest", "limit", "auto_off"}

#: The keys of a control block's absorption, and the ones of them that
#: absorption.resolve_settings reads. See monitoring/control/absorption.py.
ABSORPTION_SETTINGS = ("long_hours", "short_hours", "long_below_pct",
                       "short_at_pct")
ABSORPTION_KEYS = {"source", "stale_after", "charger", "request_file",
                   "switch_file", "state_file"} | set(ABSORPTION_SETTINGS)

#: Keys an irrigation load may carry, and the keys of each of its blocks.
IRRIGATION_KEYS = {"type", "enabled", "on_stale_data", "inverter", "pump",
                   "sources", "stale_after", "shunt_stale_after", "schedule",
                   "start_conditions", "continue_conditions", "limits",
                   "dry_run_check", "absolute_max_run", "state_file",
                   "floor"}
IRRIGATION_INVERTER_KEYS = {"control_pin", "polarity", "settle_after_on"}
IRRIGATION_PUMP_KEYS = {"control_pin", "polarity",
                        "settle_before_inverter_off", "readback"}
IRRIGATION_READBACK_KEYS = {"source", "pin", "expect_amps"}
IRRIGATION_SOURCES = ("soc", "volts", "shunt", "charge_state")
IRRIGATION_SCHEDULE_KEYS = {"every_days", "starts"}
IRRIGATION_START_KEYS = {"at", "run"}
IRRIGATION_START_CONDITION_KEYS = {"charge_state_was_in", "within",
                                   "soc_above_pct", "battery_volts_above"}
IRRIGATION_CONTINUE_KEYS = {"max_run", "soc_above_pct", "battery_volts_above"}
IRRIGATION_LIMIT_KEYS = {"cooldown", "max_amp_hours_per_day",
                         "failed_start_lockout"}
IRRIGATION_DRY_KEYS = {"settle", "deadline"}
TIER_KEYS = {"below_pct", "schedule"}
SCHEDULE_KEYS = {"type", "on_from", "on_to", "on_windows"}
WINDOW_KEYS = {"from", "to"}


class SpecError(ValueError):
    """A control block that will not be acted on."""


def _fail(where, message):
    raise SpecError("%s: %s" % (where, message))


def check_control_keys(control):
    """Refuse a control block whose own keys are wrong, and nothing more.

    Separate from the rest because it can be applied to every node file in
    the repository, including the ones that specify loads for hardware and
    load types this controller does not drive yet. Those cannot be fully
    validated, but their block-level keys can, and a wrong key there is the
    kind that lies quiet: the validator is otherwise reached only when a
    controller starts, a controller starts only where control is enabled, so
    a refused key sits in a file with control off until the day somebody
    turns it on, an hour from the nearest road.
    """
    _retired("control", control, RETIRED_CONTROL_KEYS)
    _only("control", control, CONTROL_KEYS)


def _retired(where, mapping, retired):
    if not isinstance(mapping, dict):
        return
    for key in sorted(set(mapping) & set(retired)):
        _fail(where, "%s is not read here: %s" % (key, retired[key]))


def _only(where, mapping, allowed):
    if not isinstance(mapping, dict):
        _fail(where, "expected a mapping, found %s" % type(mapping).__name__)
    unknown = set(mapping) - allowed
    if unknown:
        _fail(where, "unknown key(s) %s; a typo here leaves the default in "
                     "place and the file reads as though it did not"
                     % ", ".join(sorted(unknown)))


def _enabled(where, value):
    """Whether a load is on, refusing anything that is not a yes or a no.

    The same rule the device loader applies, and for the same reason: a loose
    test is the wrong way round for a setting whose whole purpose is to stop
    something. `enabled: "false"` is a non-empty string and would read as
    yes, and `enabled: 0` would read as no while looking like a typo for
    something else.
    """
    if not isinstance(value, bool):
        _fail(where, "enabled must be true or false, found %r; a string or a "
                     "number here would be read as a yes or a no by accident"
                     % (value,))
    return value


def _number(where, value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(where, "%s must be a number, found %r" % (what, value))
    value = float(value)
    # YAML spells these .nan and .inf. Every comparison against a NaN is
    # false, so a bound that is one passes every order check below and then
    # never trips.
    if value != value or value in (float("inf"), float("-inf")):
        _fail(where, "%s must be finite, found %r" % (what, value))
    return value


def _minutes(where, value, what):
    """A wall time written as HH:MM, as minutes after midnight."""
    if not isinstance(value, str) or ":" not in value:
        _fail(where, "%s must be a time written as HH:MM, found %r"
                     % (what, value))
    hours, _, minutes = value.partition(":")
    try:
        hour, minute = int(hours), int(minutes)
    except ValueError:
        _fail(where, "%s is not a time: %r" % (what, value))
    # Each part in range, not just their sum. Checking the total accepts
    # 12:75 as 13:15 and 23:60 as midnight, which is a typo read as a time.
    if not 0 <= hour <= 24 or not 0 <= minute < 60 or hour * 60 + minute > 24 * 60:
        _fail(where, "%s is not a time of day: %r" % (what, value))
    return hour * 60 + minute


def _duration(where, value, what, allow_negative=False, allow_zero=True):
    """A duration in seconds, refusing the signs that cannot be meant.

    Negatives are allowed by the parser because a solar window needs them,
    so the sign check belongs here where the meaning is known. A negative or
    zero staleness limit makes every reading stale forever, and a negative
    minimum time is a timer that has always expired.
    """
    try:
        seconds = _seconds(value, what)
    except DurationError as exc:
        _fail(where, str(exc))
    if not allow_negative and seconds < 0:
        _fail(where, "%s cannot be negative, found %r" % (what, value))
    if not allow_zero and seconds <= 0:
        _fail(where, "%s must be positive, found %r; a staleness limit of "
                     "zero makes every reading stale forever" % (what, value))
    return seconds


def _source(where, raw, devices):
    _only(where, raw, SOURCE_KEYS)
    for key in ("device", "field"):
        if not isinstance(raw.get(key), str) or not raw[key]:
            _fail(where, "needs a %s" % key)
    if raw["device"] not in devices:
        _fail(where, "names device %r, which this node does not declare, or "
                     "which is declared and disabled. Either way nothing will "
                     "ever write a reading for it, so nothing would ever "
                     "inform a decision and the controller would run and do "
                     "nothing. Known: %s"
                     % (raw["device"], ", ".join(sorted(devices)) or "none"))
    return {"device": raw["device"], "field": raw["field"]}


def _floor(where, raw, devices):
    _only(where, raw, FLOOR_KEYS)
    sources = raw.get("sources")
    if not isinstance(sources, list) or not sources:
        _fail(where, "needs at least one source")

    out = []
    for index, entry in enumerate(sources):
        at = "%s source %d" % (where, index)
        _only(at, entry, FLOOR_SOURCE_KEYS)
        source = _source(at, {"device": entry.get("device"),
                              "field": entry.get("field")}, devices)
        for key in ("shed_below", "restore_above"):
            if key not in entry:
                _fail(at, "needs %s; a floor with one bound is a threshold "
                          "that chatters" % key)
        shed = _number(at, entry["shed_below"], "shed_below")
        restore = _number(at, entry["restore_above"], "restore_above")
        if restore <= shed:
            _fail(at, "restore_above (%g) must be above shed_below (%g), or "
                      "the floor can never release" % (restore, shed))
        source["shed_below"] = shed
        source["restore_above"] = restore
        fallback = entry.get("fallback", False)
        if not isinstance(fallback, bool):
            _fail(at, "fallback must be true or false, found %r" % (fallback,))
        source["fallback"] = fallback
        out.append(source)
    if all(source["fallback"] for source in out):
        _fail(where, "every source is a fallback, so there is nothing for "
                     "them to stand in for; mark the source to trust first "
                     "as fallback: false")
    return {"sources": out}


def _schedule(where, raw):
    _only(where, raw, SCHEDULE_KEYS)
    kind = raw.get("type")
    if kind not in SCHEDULE_TYPES:
        _fail(where, "type must be one of %s, found %r"
                     % (", ".join(SCHEDULE_TYPES), kind))

    if kind == "never":
        if set(raw) - {"type"}:
            _fail(where, "a never schedule takes no other keys")
        return {"type": "never"}

    if kind == "clock":
        for key in ("on_from", "on_to"):
            if key not in raw:
                _fail(where, "a clock schedule needs %s" % key)
        if "on_windows" in raw:
            _fail(where, "a clock schedule takes no on_windows")
        start = _minutes(where, raw["on_from"], "on_from")
        end = _minutes(where, raw["on_to"], "on_to")
        if start == end:
            _fail(where, "on_from and on_to are both %s, which is either a "
                         "whole day or none of it" % raw["on_from"])
        return {"type": "clock", "on_from": start, "on_to": end}

    windows = raw.get("on_windows")
    if not isinstance(windows, list) or not windows:
        _fail(where, "a solar schedule needs at least one window")
    if {"on_from", "on_to"} & set(raw):
        _fail(where, "a solar schedule takes no on_from or on_to")

    out = []
    for index, window in enumerate(windows):
        at = "%s window %d" % (where, index)
        _only(at, window, WINDOW_KEYS)
        edges = {}
        for edge in ("from", "to"):
            if edge not in window:
                _fail(at, "needs a %s" % edge)
            pair = window[edge]
            if not isinstance(pair, list) or len(pair) != 2:
                _fail(at, "%s must be an event and an offset, such as "
                          "[sunrise, -1h]" % edge)
            event, offset = pair
            if event not in SOLAR_EVENTS:
                _fail(at, "%s names %r; it must be one of %s"
                          % (edge, event, ", ".join(SOLAR_EVENTS)))
            # A timedelta, not a number of seconds. Every other duration
            # here is compared against the monotonic clock and stays a
            # float, but a solar offset is added to a datetime, and adding a
            # float to a datetime raises rather than guessing at a unit.
            # Converting at the point where the unit is known keeps the
            # choice in one place.
            edges[edge] = (event, datetime.timedelta(
                seconds=_duration(at, offset, "%s offset" % edge,
                                  allow_negative=True)))
        if (edges["from"][0] == edges["to"][0]
                and edges["from"][1] >= edges["to"][1]):
            # Measured from the same event, so the comparison is exact. A
            # window that ends before it starts is never on, and the tier
            # then reads as scheduled while behaving as never.
            _fail(at, "the window ends at or before it starts, so it can "
                      "never be on")
        out.append(edges)
    return {"type": "solar", "on_windows": out}


def _ladder(where, raw, devices):
    _only(where, raw, LADDER_KEYS)
    # restore_dwell is required rather than defaulted to nothing. Entry
    # needs consecutive readings so one glitched sample cannot latch a tier;
    # release with no dwell lets one glitched sample clear every tier at
    # once, and the minimum run time then extends the mistake. The dwell is
    # timed between readings too, so one shorter than stale_after lets a
    # single high sample, held while it is still fresh, clear a tier.
    for key in ("source", "stale_after", "release_margin_pct", "tiers",
                "restore_dwell"):
        if key not in raw:
            _fail(where, "needs %s" % key)

    tiers = raw["tiers"]
    if not isinstance(tiers, list) or not tiers:
        _fail(where, "needs at least one tier")

    margin = _number(where, raw["release_margin_pct"], "release_margin_pct")
    if margin <= 0:
        _fail(where, "release_margin_pct must be positive, or a tier releases "
                     "at the value that latched it and the relay chatters")

    entered = raw.get("enter_after_readings", 2)
    if isinstance(entered, bool) or not isinstance(entered, int) or entered < 1:
        _fail(where, "enter_after_readings must be a whole number of at least "
                     "one, found %r" % (entered,))

    out_tiers = []
    previous = None
    for index, tier in enumerate(tiers):
        at = "%s tier %d" % (where, index)
        _only(at, tier, TIER_KEYS)
        for key in TIER_KEYS:
            if key not in tier:
                _fail(at, "needs %s" % key)
        below = _number(at, tier["below_pct"], "below_pct")
        if not 0 < below <= 100:
            _fail(at, "below_pct must be a percentage above zero, found %r"
                      % (tier["below_pct"],))
        if previous is not None and below >= previous:
            # The latched set is a prefix of the ladder only because the
            # tiers descend strictly and share one margin. Everything that
            # reasons about depth depends on it.
            _fail(at, "below_pct (%g) must be below the tier before it (%g); "
                      "the ladder has to descend strictly" % (below, previous))
        previous = below
        out_tiers.append({"below_pct": below,
                          "schedule": _schedule(at + " schedule",
                                                tier["schedule"])})

    stale_after = _duration(where, raw["stale_after"], "stale_after",
                            allow_zero=False)
    dwell = _duration(where, raw["restore_dwell"], "restore_dwell")
    if dwell < stale_after:
        _fail(where, "restore_dwell (%gs) must be at least stale_after (%gs), "
                     "or one high reading, held while it is fresh, releases a "
                     "tier" % (dwell, stale_after))

    return {
        "source": _source(where + " source", raw["source"], devices),
        "stale_after": stale_after,
        "release_margin_pct": margin,
        "enter_after_readings": entered,
        "restore_dwell": dwell,
        # A floor key present and empty is refused rather than read as no
        # floor: the likeliest cause is a half-deleted one, and silently
        # dropping the only rule with nothing above it is the wrong way to
        # resolve an ambiguity.
        "floor": (_floor(where + " floor", raw["floor"], devices)
                  if "floor" in raw else None),
        "tiers": out_tiers,
    }


def _fan(where, raw, devices):
    """A CPU fan's source and its two bounds.

    Two bounds, not one threshold, and strictly apart. A fan switched at a
    single temperature runs for one poll and stops for the next while the
    chip sits on that number.
    """
    for key in ("source", "stale_after", "run_above_f", "stop_below_f"):
        if key not in raw:
            _fail(where, "needs %s" % key)
    run = _number(where, raw["run_above_f"], "run_above_f")
    stop = _number(where, raw["stop_below_f"], "stop_below_f")
    if run <= stop:
        _fail(where, "run_above_f (%g) must be above stop_below_f (%g), or "
                     "the fan chatters at one temperature" % (run, stop))
    return {
        "source": _source(where + " source", raw["source"], devices),
        "stale_after": _duration(where, raw["stale_after"], "stale_after",
                                 allow_zero=False),
        "run_above_f": run,
        "stop_below_f": stop,
    }


def _vent_fan(where, raw, devices):
    """A vent fan's two sensors, its two conditions and its dwells.

    Each condition's bounds must leave a gap, or the fan chatters on a number
    the air can sit at for hours.
    """
    for key in ("inside", "outside", "stale_after", "run_if_all",
                "stop_if_any", "run_dwell", "stop_dwell"):
        if key not in raw:
            _fail(where, "needs %s" % key)
    if raw.get("on_stale_data", "deny") != "deny":
        _fail(where, "on_stale_data must be deny: with no temperature there "
                     "is nothing to say the air outside is any cooler")
    readback = raw.get("readback") or {}
    if readback.get("source", "none") != "none":
        _fail(where, "readback is not acted on, so its source must be none")
    if raw["inside"] == raw["outside"]:
        _fail(where, "inside and outside must be different sensors, or the "
                     "air can never read cooler")
    for key, allowed in (("run_if_all", VENT_RUN_KEYS),
                         ("stop_if_any", VENT_STOP_KEYS)):
        if not isinstance(raw[key], dict):
            _fail(where, "%s must be a mapping" % key)
        _only(where + " " + key, raw[key], allowed)
    run, stop = raw["run_if_all"], raw["stop_if_any"]
    for block, key in ((run, "inside_above_f"), (run, "outside_cooler_by_f"),
                       (stop, "inside_below_f"),
                       (stop, "outside_cooler_by_less_than_f")):
        if key not in block:
            _fail(where, "needs %s" % key)
    inside_run = _number(where, run["inside_above_f"], "inside_above_f")
    inside_stop = _number(where, stop["inside_below_f"], "inside_below_f")
    cooler_run = _number(where, run["outside_cooler_by_f"],
                         "outside_cooler_by_f")
    cooler_stop = _number(where, stop["outside_cooler_by_less_than_f"],
                          "outside_cooler_by_less_than_f")
    if inside_run <= inside_stop:
        _fail(where, "inside_above_f (%g) must be above inside_below_f (%g)"
                     % (inside_run, inside_stop))
    if cooler_run <= cooler_stop:
        _fail(where, "outside_cooler_by_f (%g) must be above "
                     "outside_cooler_by_less_than_f (%g)"
                     % (cooler_run, cooler_stop))
    floor = stop.get("outside_below_f")
    return {
        "inside": _source(where + " inside", raw["inside"], devices),
        "outside": _source(where + " outside", raw["outside"], devices),
        "stale_after": _duration(where, raw["stale_after"], "stale_after",
                                 allow_zero=False),
        "inside_above_f": inside_run,
        "inside_below_f": inside_stop,
        "outside_cooler_by_f": cooler_run,
        "outside_cooler_by_less_than_f": cooler_stop,
        "outside_below_f": (None if floor is None
                            else _number(where, floor, "outside_below_f")),
        "run_dwell": _duration(where, raw["run_dwell"], "run_dwell"),
        "stop_dwell": _duration(where, raw["stop_dwell"], "stop_dwell"),
    }


def _block(where, raw, key, allowed):
    """One required nested mapping, with its keys checked."""
    if key not in raw:
        _fail(where, "needs %s" % key)
    if not isinstance(raw[key], dict):
        _fail(where, "%s must be a mapping" % key)
    _only("%s %s" % (where, key), raw[key], allowed)
    return raw[key]


def _required(where, block, *keys):
    for key in keys:
        if key not in block:
            _fail(where, "needs %s" % key)


def _sources(where, raw, devices):
    """A non-empty list of sources, from a block's `sources` key."""
    sources = raw.get("sources")
    if not isinstance(sources, list) or not sources:
        _fail(where, "needs at least one entry in sources")
    return [_source("%s source %d" % (where, index), entry, devices)
            for index, entry in enumerate(sources)]


def _preheat(where, raw, devices):
    """The preheat before sunrise, or None when there is none.

    Switched off, it needs nothing else and names nothing, so it can be turned
    off in the file without the forecast device having to exist.
    """
    if "preheat" not in raw:
        return None
    block = _block(where, raw, "preheat", PREHEAT_KEYS)
    at = where + " preheat"
    if not _enabled(at, block.get("enabled", True)):
        return None
    _required(at, block, "lead", "soc", "soc_above_pct", "forecast")
    soc = _block(at, block, "soc", PREHEAT_SOC_KEYS)
    forecast = _block(at, block, "forecast", PREHEAT_FORECAST_KEYS)
    _required(at + " soc", soc, "sources", "stale_after")
    _required(at + " forecast", forecast, "source", "above_wm2", "stale_after")

    floor = _number(at, block["soc_above_pct"], "soc_above_pct")
    if not 0 <= floor < 100:
        _fail(at, "soc_above_pct must be a percentage below 100, found %r"
                  % (block["soc_above_pct"],))
    above = _number(at, forecast["above_wm2"], "above_wm2")
    if above < 0:
        _fail(at, "above_wm2 cannot be negative, found %g" % above)

    lead = _duration(at, block["lead"], "lead", allow_zero=False)
    aged = _duration(at, forecast["stale_after"], "forecast stale_after",
                     allow_zero=False)
    # The reading says nothing about which sunrise it describes. Kept under a
    # day together, the oldest forecast believed at the start of the lead was
    # still taken after the sunrise before this one, so this is the one it is
    # about.
    if lead + aged >= DAY_SECONDS:
        _fail(at, "the forecast's stale_after plus the lead must stay under a "
                  "day, or a forecast about an earlier sunrise could pass for "
                  "this one")
    return {
        # A timedelta, because it is taken from a sunrise, as a solar window's
        # offset is.
        "lead": datetime.timedelta(seconds=lead),
        "soc_sources": _sources(at + " soc", soc, devices),
        "soc_stale_after": _duration(at, soc["stale_after"], "soc stale_after",
                                     allow_zero=False),
        "soc_above_pct": floor,
        "forecast_source": _source(at + " forecast source", forecast["source"],
                                   devices),
        "forecast_above_wm2": above,
        "forecast_stale_after": aged,
    }


def _charge_floor(where, raw, devices):
    """The charge below which heat has to be confirmed, or None when unset."""
    if "charge_floor" not in raw:
        return None
    block = _block(where, raw, "charge_floor", CHARGE_FLOOR_KEYS)
    at = where + " charge_floor"
    _required(at, block, "sources", "below_pct", "stale_after")
    below = _number(at, block["below_pct"], "below_pct")
    if not 0 < below < 100:
        _fail(at, "below_pct must be a percentage between 0 and 100, found %r"
                  % (block["below_pct"],))
    return {
        "sources": _sources(at, block, devices),
        "below_pct": below,
        "stale_after": _duration(at, block["stale_after"], "stale_after",
                                 allow_zero=False),
    }


def _battery_heater(where, raw, devices):
    """A battery heater's sensors, bounds, gates, limits and preheat.

    Three things are refused here because a heater quietly doing the other thing
    is the failure they would hide: a production gate switched off, which would
    run it all night; a fallback source, which nothing reads; and a readback,
    because heat tape with its own thermostat draws nothing for much of the time
    it is commanded, so a heater drawing nothing is not evidence of a fault.
    """
    if "on_stale_data" not in raw:
        _fail(where, "needs on_stale_data: one of %s" % ", ".join(HEATER_ON_STALE))
    if raw["on_stale_data"] not in HEATER_ON_STALE:
        _fail(where, "on_stale_data must be one of %s, found %r"
                     % (", ".join(HEATER_ON_STALE), raw["on_stale_data"]))
    readback = raw.get("readback") or {}
    if not isinstance(readback, dict) or readback.get("source", "none") != "none":
        _fail(where, "readback is not acted on, so its source must be none")

    temperature = _block(where, raw, "temperature", HEATER_TEMPERATURE_KEYS)
    start = _block(where, raw, "heat_if_all", HEATER_START_KEYS)
    stop = _block(where, raw, "stop_if_any", HEATER_STOP_KEYS)
    production = _block(where, raw, "require_production",
                        HEATER_PRODUCTION_KEYS)
    limits = _block(where, raw, "limits", HEATER_LIMIT_KEYS)
    _required(where, raw, "heat_dwell", "stop_dwell")
    _required(where + " temperature", temperature, "sources",
              "max_disagreement_f", "stale_after")
    _required(where, start, "coldest_below_f")
    _required(where, stop, "coldest_above_f", "any_sensor_above_f")
    _required(where + " require_production", production, "source",
              "above_volts", "stale_after")
    _required(where + " limits", limits, "max_run_per_day", "cooldown")

    if temperature.get("fallback_sources"):
        _fail(where, "fallback_sources must be empty: nothing reads them, and "
                     "with no temperature this heats on production alone")
    if not _enabled(where + " require_production",
                    production.get("enabled", True)):
        _fail(where, "require_production cannot be switched off: with nothing "
                     "to say the sun is up, the heater would run all night")

    low = _number(where, start["coldest_below_f"], "coldest_below_f")
    high = _number(where, stop["coldest_above_f"], "coldest_above_f")
    hard = _number(where, stop["any_sensor_above_f"], "any_sensor_above_f")
    if high <= low:
        _fail(where, "coldest_above_f (%g) must be above coldest_below_f (%g), "
                     "or the heater chatters at one temperature" % (high, low))
    if hard <= high:
        _fail(where, "any_sensor_above_f (%g) must be above coldest_above_f "
                     "(%g), or the hard stop is the working stop" % (hard, high))
    disagreement = _number(where, temperature["max_disagreement_f"],
                           "max_disagreement_f")
    if disagreement <= 0:
        _fail(where, "max_disagreement_f must be positive, or two good sensors "
                     "always count as disagreeing")

    cap = _duration(where, limits["max_run_per_day"], "max_run_per_day",
                    allow_zero=False)
    if cap > DAY_SECONDS:
        _fail(where, "max_run_per_day cannot be more than a day, or it never "
                     "limits anything")
    return {
        "on_stale_data": raw["on_stale_data"],
        "sources": _sources(where + " temperature", temperature, devices),
        "stale_after": _duration(where, temperature["stale_after"],
                                 "stale_after", allow_zero=False),
        "max_disagreement_f": disagreement,
        "coldest_below_f": low,
        "coldest_above_f": high,
        "any_sensor_above_f": hard,
        "heat_dwell": _duration(where, raw["heat_dwell"], "heat_dwell"),
        "stop_dwell": _duration(where, raw["stop_dwell"], "stop_dwell"),
        "production": {
            "source": _source(where + " require_production source",
                              production["source"], devices),
            "above_volts": _number(where, production["above_volts"],
                                   "above_volts"),
            "stale_after": _duration(where, production["stale_after"],
                                     "production stale_after",
                                     allow_zero=False),
        },
        "max_run_per_day": cap,
        "cooldown": _duration(where, limits["cooldown"], "cooldown"),
        "preheat": _preheat(where, raw, devices),
        "charge_floor": _charge_floor(where, raw, devices),
    }


def _relay_part(where, raw, keys):
    _only(where, raw, keys)
    pin = raw.get("control_pin")
    if isinstance(pin, bool) or not isinstance(pin, int):
        _fail(where, "needs a control_pin, found %r" % (pin,))
    if raw.get("polarity") != "energize_to_connect":
        # A dead controller must leave the pump and the inverter off.
        _fail(where, "polarity must be energize_to_connect, so a dead "
                     "controller leaves it off")
    return {"control_pin": pin, "polarity": raw["polarity"]}


def _irrigation_start_at(where, value):
    if isinstance(value, str):
        return ("clock", _minutes(where, value, "at"))
    if (isinstance(value, list) and len(value) == 2
            and value[0] in SOLAR_EVENTS):
        return ("solar", value[0], datetime.timedelta(seconds=_duration(
            where, value[1], "at offset", allow_negative=True)))
    _fail(where, "at must be a time written as HH:MM, or an event and an "
                 "offset such as [sunrise, 1h], found %r" % (value,))


def _sequenced_ac(name, where, raw, devices):
    """An irrigation load: an inverter, a pump behind it, and its rules."""
    from monitoring.drivers import vedirect
    if raw.get("on_stale_data", "deny") != "deny":
        _fail(where, "on_stale_data must be deny: irrigation does not run "
                     "on a reading it cannot trust")

    def block(key, keys):
        value = raw.get(key)
        if not isinstance(value, dict):
            _fail(where, "needs a %s block" % key)
        _only("%s %s" % (where, key), value, keys)
        return value

    def need(at, mapping, key):
        if key not in mapping:
            _fail(at, "needs %s" % key)
        return mapping[key]

    inverter_raw = block("inverter", IRRIGATION_INVERTER_KEYS)
    inverter = _relay_part(where + " inverter", inverter_raw,
                           IRRIGATION_INVERTER_KEYS)
    # Not zero: the pump must start on a later pass than the inverter.
    inverter["settle"] = _duration(where + " inverter", need(
        where + " inverter", inverter_raw, "settle_after_on"),
        "settle_after_on", allow_zero=False)

    pump_raw = block("pump", IRRIGATION_PUMP_KEYS)
    pump = _relay_part(where + " pump", pump_raw, IRRIGATION_PUMP_KEYS)
    pump["settle_off"] = _duration(where + " pump", need(
        where + " pump", pump_raw, "settle_before_inverter_off"),
        "settle_before_inverter_off")
    readback = pump_raw.get("readback")
    at = where + " pump readback"
    _only(at, readback, IRRIGATION_READBACK_KEYS)
    if readback.get("source") != "load" or readback.get("pin") is not None:
        _fail(at, "source must be load and pin null: the pump is checked on "
                  "the battery current the shunt measures")
    expect = need(at, readback, "expect_amps")
    _only(at + " expect_amps", expect, {"min", "max"})
    low = _number(at, need(at, expect, "min"), "expect_amps min")
    high = _number(at, need(at, expect, "max"), "expect_amps max")
    if not 0 < low < high:
        _fail(at, "expect_amps needs 0 < min < max")
    pump["expect_amps"] = (low, high)

    sources_raw = block("sources", set(IRRIGATION_SOURCES))
    sources = {}
    for key in IRRIGATION_SOURCES:
        sources[key] = _source("%s sources %s" % (where, key),
                               need(where + " sources", sources_raw, key),
                               devices)

    schedule = None
    schedule_raw = raw.get("schedule")
    if schedule_raw not in (None, [], {}):
        at = where + " schedule"
        _only(at, schedule_raw, IRRIGATION_SCHEDULE_KEYS)
        every = need(at, schedule_raw, "every_days")
        if isinstance(every, bool) or not isinstance(every, int) or every < 1:
            _fail(at, "every_days must be a whole number of days, 1 or more")
        starts = need(at, schedule_raw, "starts")
        if not isinstance(starts, list) or not starts:
            _fail(at, "needs at least one start")
        parsed = []
        for index, entry in enumerate(starts):
            here = "%s start %d" % (at, index)
            _only(here, entry, IRRIGATION_START_KEYS)
            parsed.append({
                "at": _irrigation_start_at(here, need(here, entry, "at")),
                "run": _duration(here, need(here, entry, "run"), "run",
                                 allow_zero=False)})
        schedule = {"every_days": every, "starts": parsed}

    start_raw = block("start_conditions", IRRIGATION_START_CONDITION_KEYS)
    at = where + " start_conditions"
    states = need(at, start_raw, "charge_state_was_in")
    codes = {label: code for code, label in vedirect.CHARGE_STATE.items()}
    if not isinstance(states, list) or not states or any(
            state not in codes for state in states):
        _fail(at, "charge_state_was_in must list charge states from: %s"
                  % ", ".join(sorted(codes)))
    start = {
        "charge_state_names": list(states),
        "charge_state_codes": {codes[state] for state in states},
        "charge_state_within": _duration(at, need(at, start_raw, "within"),
                                         "within", allow_zero=False),
        "soc_above": _number(at, need(at, start_raw, "soc_above_pct"),
                             "soc_above_pct"),
        "volts_above": _number(at, need(at, start_raw,
                                        "battery_volts_above"),
                               "battery_volts_above"),
    }

    keep_raw = block("continue_conditions", IRRIGATION_CONTINUE_KEYS)
    at = where + " continue_conditions"
    keep = {
        "max_run": _duration(at, need(at, keep_raw, "max_run"), "max_run",
                             allow_zero=False),
        "soc_above": _number(at, need(at, keep_raw, "soc_above_pct"),
                             "soc_above_pct"),
        "volts_above": _number(at, need(at, keep_raw, "battery_volts_above"),
                               "battery_volts_above"),
    }
    if keep["soc_above"] >= start["soc_above"] or (
            keep["volts_above"] >= start["volts_above"]):
        # The start minimums are also where an inverter held off by the
        # battery comes back on, so they must sit above the stops.
        _fail(at, "the continue minimums must be below the start minimums")

    limits_raw = block("limits", IRRIGATION_LIMIT_KEYS)
    at = where + " limits"
    lockout = need(at, limits_raw, "failed_start_lockout")
    if isinstance(lockout, bool) or not isinstance(lockout, int) or \
            lockout < 1:
        _fail(at, "failed_start_lockout must be a whole number, 1 or more")
    limits = {
        "cooldown": _duration(at, need(at, limits_raw, "cooldown"),
                              "cooldown"),
        "max_amp_hours": _number(at, need(at, limits_raw,
                                          "max_amp_hours_per_day"),
                                 "max_amp_hours_per_day"),
        "failed_start_lockout": lockout,
    }

    dry_raw = block("dry_run_check", IRRIGATION_DRY_KEYS)
    at = where + " dry_run_check"
    dry = {"settle": _duration(at, need(at, dry_raw, "settle"), "settle"),
           "deadline": _duration(at, need(at, dry_raw, "deadline"),
                                 "deadline", allow_zero=False)}

    absolute = _duration(where, need(where, raw, "absolute_max_run"),
                         "absolute_max_run", allow_zero=False)
    if keep["max_run"] > absolute:
        _fail(where, "max_run cannot be longer than absolute_max_run")
    state_file = raw.get("state_file")
    if not isinstance(state_file, str) or not state_file.startswith("/"):
        _fail(where, "state_file must be an absolute path")

    return {
        "name": name, "type": "sequenced_ac",
        "inverter": inverter, "pump": pump, "sources": sources,
        "stale_after": _duration(where, need(where, raw, "stale_after"),
                                 "stale_after", allow_zero=False),
        "shunt_stale_after": _duration(
            where, need(where, raw, "shunt_stale_after"),
            "shunt_stale_after", allow_zero=False),
        "schedule": schedule, "start": start, "continue": keep,
        "limits": limits, "dry_run_check": dry,
        "absolute_max_run": absolute, "state_file": state_file,
        # The node's battery floor, the one the camera branches have. A
        # cell under it stops irrigation and the inverter however the pack
        # voltage and the charge read.
        "floor": _floor(where + " floor", need(where, raw, "floor"),
                        devices),
        # Not timed by the minimum run and off times: the sequence times
        # itself.
        "min_run": 0.0, "min_off": 0.0,
    }


def load_spec(name, raw, devices):
    """Parse one load. Returns the spec a decision can act on."""
    where = "load %s" % name
    if not isinstance(raw, dict):
        _fail(where, "expected a mapping, found %s" % type(raw).__name__)

    kind = raw.get("type")

    # The type and the enable are read before the keys are checked, so a
    # deferred load can keep the specification its deferral exists to
    # preserve. Checking keys first would refuse the irrigation block for
    # declaring an inverter and a pump, and the only accepted form would be
    # the load stripped to two lines, which deletes the work.
    if kind in DEFERRED_TYPES:
        if _enabled(where, raw.get("enabled", True)):
            _fail(where, "type %r is specified but not driven yet, so it must "
                         "be enabled: false with the reason in a comment. An "
                         "enabled load nothing drives is indistinguishable "
                         "from one that works" % kind)
        return None
    if kind not in DRIVEN_TYPES:
        _fail(where, "type %r is not a type this controller drives; known: %s"
                     % (kind, ", ".join(DRIVEN_TYPES + DEFERRED_TYPES)))
    if kind == "sequenced_ac":
        _only(where, raw, IRRIGATION_KEYS)
        if not _enabled(where, raw.get("enabled", True)):
            return None
        return _sequenced_ac(name, where, raw, devices)

    _only(where, raw, {"cpu_fan": CPU_FAN_KEYS,
                       "vent_fan": VENT_FAN_KEYS,
                       "battery_heating": HEATER_KEYS}.get(kind, LOAD_KEYS))
    if not _enabled(where, raw.get("enabled", True)):
        return None

    pin = raw.get("control_pin")
    if isinstance(pin, bool) or not isinstance(pin, int):
        _fail(where, "needs a control_pin, found %r" % (pin,))

    polarity = raw.get("polarity")
    if polarity not in relay.POLARITIES:
        _fail(where, "polarity must be one of %s; it decides what a dead "
                     "controller leaves behind and there is no safe default"
                     % ", ".join(relay.POLARITIES))

    out = {
        "name": name,
        "type": kind,
        "control_pin": pin,
        "polarity": polarity,
        "min_run": _duration(where, raw.get("min_run", 0), "min_run"),
        "min_off": _duration(where, raw.get("min_off", 0), "min_off"),
    }
    if kind == "cpu_fan":
        out.update(_fan(where, raw, devices))
        return out
    if kind == "vent_fan":
        out.update(_vent_fan(where, raw, devices))
        return out
    if kind == "battery_heating":
        out.update(_battery_heater(where, raw, devices))
        return out

    if "shed_ladder" not in raw:
        _fail(where, "needs a shed_ladder")
    out["shed_ladder"] = _ladder(where + " shed_ladder", raw["shed_ladder"],
                                 devices)
    if "auto_off" in raw:
        out["auto_off"] = _auto_off(where, name, raw["auto_off"])
    return out


def _auto_off(where, name, raw):
    where = where + " auto_off"
    if not isinstance(raw, dict):
        _fail(where, "expected a mapping, found %s" % type(raw).__name__)
    _only(where, raw, AUTO_OFF_KEYS)
    follows = raw.get("follows")
    if (not isinstance(follows, list) or not follows
            or not all(isinstance(item, str) for item in follows)):
        _fail(where, "follows must list the loads it goes off with")
    if name in follows:
        _fail(where, "a load cannot follow itself")
    return {
        "follows": list(follows),
        "min_gap": _duration(where, raw.get("min_gap", "2h"), "min_gap",
                             allow_zero=False),
        "lead": _duration(where, raw.get("lead", "2m"), "lead"),
    }


def load_control(node):
    """Every load on a node that a controller should drive.

    Refuses the whole block rather than dropping the load it cannot read. A
    controller running three loads out of four, on a machine nobody can
    reach, is worse than one that refuses to start and says why.
    """
    check_control_keys(node.control)
    # Enabled devices only. A disabled one never writes the cache, so a
    # ladder naming it would wait forever on a reading that cannot come.
    devices = {device.name for device in node.devices if device.enabled}
    loads = {}
    for name in (node.control.get("loads") or {}):
        if not isinstance(name, str):
            _fail("load %r" % (name,), "a load name must be text; quote it")
        if name.startswith("_"):
            _fail("load %r" % (name,), "a load name cannot start with an "
                                       "underscore; the loop's own state "
                                       "keys do")
    for name in sorted((node.control.get("loads") or {})):
        spec = load_spec(name, node.control["loads"][name], devices)
        if spec is not None:
            loads[name] = spec
    if loads:
        trigger = node.control.get("relay_trigger")
        if isinstance(trigger, bool) or trigger not in relay.TRIGGERS:
            _fail("control", "relay_trigger must be one of %s, found %r. It "
                             "says whether the relay board energizes a coil on "
                             "a high input or a low one, the two drive every "
                             "load in opposite directions, and there is no "
                             "safe default" % (", ".join(relay.TRIGGERS),
                                               trigger))
        for spec in loads.values():
            spec["trigger"] = trigger
    for name, spec in loads.items():
        for followed in (spec.get("auto_off") or {}).get("follows", ()):
            if "shed_ladder" not in loads.get(followed, {}):
                _fail("load %s auto_off" % name,
                      "follows %r, which is not an enabled load with a shed "
                      "ladder" % followed)
    return loads


def load_meter(node, loads):
    """The node's load meter, or None when its control block has none.

    `shunt` is the current through the whole bank, negative while it
    discharges. `charge` lists the readings that are positive while charge
    comes in. `wired_around` names loads whose relay switches nothing, so
    switching them is not measured and their draw is part of the base load.
    """
    raw = node.control.get("meter")
    if raw is None:
        return None
    where = "control meter"
    _only(where, raw, METER_KEYS)
    devices = {device.name for device in node.devices if device.enabled}
    shunt = _source(where + " shunt", raw.get("shunt"), devices)
    charge = raw.get("charge")
    if not isinstance(charge, list) or not charge:
        _fail(where, "needs at least one source in charge: a step taken "
                     "while charge comes in would be wrong, and nothing "
                     "could tell")
    charge = [_source("%s charge %d" % (where, index), entry, devices)
              for index, entry in enumerate(charge)]
    # Named against the node file, not the loads enabled in it: a load
    # disabled for a season is still wired the way it is.
    named = set(node.control.get("loads") or {}) | set(loads)
    wired = raw.get("wired_around", [])
    if not isinstance(wired, list) or any(name not in named for name in wired):
        _fail(where, "wired_around must list loads in the node file, "
                     "found %r" % (wired,))
    state_file = raw.get("state_file")
    if not isinstance(state_file, str) or not state_file.startswith("/"):
        _fail(where, "state_file must be an absolute path")
    # A load the controller does not drive sits at its fail-safe, and for
    # one energized to shed that is running: the base load would hold it.
    # One wired around its relay is part of the base load anyway.
    running_undriven = sorted(
        name for name, load in (node.control.get("loads") or {}).items()
        if name not in loads and name not in wired and isinstance(load, dict)
        and relay.ENERGIZE_TO_SHED in [
            part.get("polarity") for part in
            [load] + [load.get(k) for k in ("inverter", "pump")]
            if isinstance(part, dict)])
    return {"shunt": shunt, "charge": charge, "wired_around": list(wired),
            "running_undriven": running_undriven, "state_file": state_file}


def load_runway(node):
    """The node's look-ahead over the days of sun, or None when its control
    block has none.

    `forecast` names the forecast device, which has to read the days ahead.
    `sources` names the charge readings: `pack_soc` is read when it is fresh
    and `shunt_soc` only when it is not. The percentage applies to the
    battery block's bank capacity. `panel_wh_per_wh_m2` is the watt-hours the
    panels put into the bank for each watt-hour per square metre the forecast
    gives, which is the array's rating in kilowatts less its losses.
    `panel_loss_wh_per_day` is what each day takes off the figure that
    gives, for light too weak or too low to charge at all.
    `floor_pct` and `margin_pct` set the charge a shed level has to keep above
    at its lowest.
    """
    raw = node.control.get("runway")
    if raw is None:
        return None
    where = "control runway"
    _only(where, raw, RUNWAY_KEYS)
    _required(where, raw, "forecast", "sources", "panel_wh_per_wh_m2")
    devices = {device.name for device in node.devices if device.enabled}
    named = raw["forecast"]
    _only(where + " forecast", named, {"device"})
    if named.get("device") not in devices:
        _fail(where + " forecast", "names device %r, which this node does "
              "not declare, or which is declared and disabled"
              % (named.get("device"),))
    declared = {device.name: device for device in node.devices}[named["device"]]
    days = declared.params.get("days", 0)
    if declared.driver != "open_meteo" or not isinstance(days, int) \
            or isinstance(days, bool) or days < runway.DAYS:
        _fail(where + " forecast", "device %r has to be an open_meteo device "
              "with days of at least %d, or there is no forecast for the "
              "days ahead" % (named["device"], runway.DAYS))
    sources = raw["sources"]
    _only(where + " sources", sources, set(RUNWAY_SOURCES))
    if not sources:
        _fail(where + " sources", "needs at least one of %s"
              % ", ".join(RUNWAY_SOURCES))
    bank = node.battery.get("bank_capacity_ah")
    if (isinstance(bank, bool) or not isinstance(bank, (int, float))
            or bank <= 0):
        _fail(where, "needs the battery block's bank_capacity_ah, which "
                     "the charge percentage applies to")
    out = {"forecast": named["device"], "bank_ah": float(bank),
           "sources": {key: _source("%s sources %s" % (where, key),
                                    sources[key], devices)
                       for key in RUNWAY_SOURCES if key in sources}}
    out["panel_wh_per_wh_m2"] = _number(where, raw["panel_wh_per_wh_m2"],
                                        "panel_wh_per_wh_m2")
    if not 0 < out["panel_wh_per_wh_m2"] <= 20:
        _fail(where, "panel_wh_per_wh_m2 must be above 0 and at most 20, "
                     "found %r" % (raw["panel_wh_per_wh_m2"],))
    out["panel_loss_wh_per_day"] = _number(
        where, raw.get("panel_loss_wh_per_day", 0), "panel_loss_wh_per_day")
    if not 0 <= out["panel_loss_wh_per_day"] <= 5000:
        _fail(where, "panel_loss_wh_per_day must be from 0 to 5000, found %r"
                     % (raw.get("panel_loss_wh_per_day"),))
    out["volts"] = _number(where, raw.get("volts", 13.2), "volts")
    if not 10 <= out["volts"] <= 16:
        _fail(where, "volts must be from 10 to 16, found %r"
                     % (raw.get("volts"),))
    out["floor_pct"] = _number(where, raw.get("floor_pct", 30), "floor_pct")
    out["margin_pct"] = _number(where, raw.get("margin_pct", 5),
                                "margin_pct")
    if not (0 <= out["floor_pct"] and 0 <= out["margin_pct"]
            and out["floor_pct"] + out["margin_pct"] < 100):
        _fail(where, "floor_pct and margin_pct must not be negative and "
                     "must add to less than 100, found %r and %r"
                     % (raw.get("floor_pct"), raw.get("margin_pct")))
    out["stale_after"] = _duration(where, raw.get("stale_after", "3h"),
                                   "stale_after", allow_zero=False)
    out["charge_stale_after"] = _duration(
        where, raw.get("charge_stale_after", "3m"), "charge_stale_after",
        allow_zero=False)
    return out


def load_resync(node):
    """The node's shunt reset detector, or None when its control block has
    none.

    `sources` names the four readings: the shunt's state of charge, volts
    and current, and the pack's state of charge. A reset is due once the
    volts are above `volts_above`, the current is within `amps_within` of
    zero either way, the pack is at least `pack_soc_at_least`, and the shunt
    reads below `shunt_soc_below`. The first three are held for `hold`, all
    on readings no older than `stale_after`. A fifth source, `cell_spread`,
    named together with `spread_below`, also holds the pack's cell voltage
    spread to at most that many volts for the same hold.

    The battery block's packs also give a ceiling: the bank cannot hold more
    than the monitored pack's own charge plus every other pack full. With a
    monitored pack and the capacity of each pack, the shunt reading more than
    `ceiling_margin_pct` (2 by default) above that ceiling, for `hold`, is
    reported as a reading the bank cannot have.
    """
    raw = node.control.get("resync")
    if raw is None:
        return None
    where = "control resync"
    _only(where, raw, RESYNC_KEYS)
    _required(where, raw, "sources", "volts_above", "amps_within",
              "pack_soc_at_least", "shunt_soc_below", "hold", "stale_after")
    named = raw["sources"]
    _only(where + " sources", named,
          set(RESYNC_SOURCES) | set(RESYNC_OPTIONAL_SOURCES))
    _required(where + " sources", named, *RESYNC_SOURCES)
    devices = {device.name for device in node.devices if device.enabled}
    out = {key: _source("%s sources %s" % (where, key), named[key], devices)
           for key in RESYNC_SOURCES}
    if ("cell_spread" in named) != ("spread_below" in raw):
        _fail(where, "cell_spread and spread_below come together: a spread "
                     "source with no limit, or a limit with no source, "
                     "would check nothing")
    if "cell_spread" in named:
        out["cell_spread"] = _source(where + " sources cell_spread",
                                     named["cell_spread"], devices)
        out["spread_below"] = _number(where, raw["spread_below"],
                                      "spread_below")
        if not 0 < out["spread_below"] <= 1:
            _fail(where, "spread_below must be above 0 and at most 1 volt, "
                         "found %r" % (raw["spread_below"],))
    out["volts_above"] = _number(where, raw["volts_above"], "volts_above")
    out["amps_within"] = _number(where, raw["amps_within"], "amps_within")
    if out["amps_within"] < 0:
        _fail(where, "amps_within cannot be negative")
    out["pack_soc_at_least"] = _number(where, raw["pack_soc_at_least"],
                                       "pack_soc_at_least")
    if not 50 <= out["pack_soc_at_least"] <= 100:
        _fail(where, "pack_soc_at_least must be from 50 to 100, found %r; "
                     "below 50 a pack that is not full would count as full"
                     % (raw["pack_soc_at_least"],))
    out["shunt_soc_below"] = _number(where, raw["shunt_soc_below"],
                                     "shunt_soc_below")
    if not 0 < out["shunt_soc_below"] <= 100:
        _fail(where, "shunt_soc_below must be above 0 and at most 100, "
                     "found %r" % (raw["shunt_soc_below"],))
    out["hold"] = _duration(where, raw["hold"], "hold", allow_zero=False)
    out["stale_after"] = _duration(where, raw["stale_after"], "stale_after",
                                   allow_zero=False)
    if out["stale_after"] >= out["hold"]:
        _fail(where, "stale_after must be shorter than hold: a reading as "
                     "old as the hold would prove the whole hold by "
                     "itself")
    margin = _number(where, raw.get("ceiling_margin_pct", 2),
                     "ceiling_margin_pct")
    if not 0 <= margin <= 50:
        _fail(where, "ceiling_margin_pct must be from 0 to 50, found %r"
                     % (raw.get("ceiling_margin_pct"),))
    out["ceiling"] = _ceiling(node.battery, margin)
    out["clamp"] = _clamp(where, raw.get("clamp"), out["ceiling"])
    out["sync"] = _sync(where, raw.get("sync"))
    if (out["clamp"] and out["sync"]
            and out["clamp"]["request_file"] != out["sync"]["request_file"]):
        _fail(where, "clamp and sync must name the same request_file: the "
                     "shunt's collector reads one file, and one request is "
                     "waiting at a time")
    return out


def _clamp(where, raw, ceiling):
    """The clamp block, or None when the node file has none.

    A clamp asks the shunt's collector to lower the shunt's count to the
    ceiling, so it has nothing to ask without a ceiling.
    """
    if raw is None:
        return None
    where += " clamp"
    _only(where, raw, CLAMP_KEYS)
    _required(where, raw, "request_file")
    path = raw["request_file"]
    if not isinstance(path, str) or not path.startswith("/"):
        _fail(where, "request_file must be an absolute path, found %r"
                     % (path,))
    if ceiling is None:
        _fail(where, "needs a battery block with a monitored pack and the "
                     "capacity of every pack, since the request is the "
                     "ceiling those give")
    return {"request_file": path,
            "retry": _duration(where, raw.get("retry", "1h"), "retry",
                               allow_zero=False)}


def _sync(where, raw):
    """The sync block, or None when the node file has none.

    A sync asks the shunt's collector to set the shunt's count to 100% once
    the bank has read full for the whole hold.
    """
    if raw is None:
        return None
    where += " sync"
    _only(where, raw, SYNC_KEYS)
    _required(where, raw, "request_file")
    path = raw["request_file"]
    if not isinstance(path, str) or not path.startswith("/"):
        _fail(where, "request_file must be an absolute path, found %r"
                     % (path,))
    return {"request_file": path,
            "retry": _duration(where, raw.get("retry", "1h"), "retry",
                               allow_zero=False)}


def load_guard(node):
    """The node's low-battery guard, or None when its control block has none.

    `sources` names the charge readings the guard reads: `pack_soc` is
    trusted whenever it is fresh and `shunt_soc` is read only when it is not,
    because the shunt's count drifts and a pack's own figure does not.
    Neither one fresh counts as a low battery.

    Below `limit_below_pct` an override that adds load is refused, except for
    one that lasts `brief`, allowed once in `brief_cooldown`. Below
    `block_below_pct` none is allowed. The limit stays in force until the
    charge reaches `rearm_pct`. An override that can add load lasts at most
    `max_duration`, and one that only reduces load at most
    `max_shed_duration`.
    """
    raw = node.control.get("guard")
    if raw is None:
        return None
    where = "control guard"
    _only(where, raw, GUARD_KEYS)
    _required(where, raw, "sources")
    named = raw["sources"]
    _only(where + " sources", named, set(GUARD_SOURCES))
    if not named:
        _fail(where + " sources", "needs at least one of %s"
              % ", ".join(GUARD_SOURCES))
    devices = {device.name for device in node.devices if device.enabled}
    out = {"sources": {key: _source("%s sources %s" % (where, key),
                                    named[key], devices)
                       for key in GUARD_SOURCES if key in named}}
    out["stale_after"] = _duration(where, raw.get("stale_after", "3m"),
                                   "stale_after", allow_zero=False)
    for key, default in (("limit_below_pct", 15), ("block_below_pct", 10),
                         ("rearm_pct", 20)):
        out[key] = _number(where, raw.get(key, default), key)
    if not 0 <= out["block_below_pct"] < out["limit_below_pct"] \
            < out["rearm_pct"] <= 100:
        _fail(where, "needs 0 <= block_below_pct < limit_below_pct < "
                     "rearm_pct <= 100, found %g, %g and %g"
                     % (out["block_below_pct"], out["limit_below_pct"],
                        out["rearm_pct"]))
    out["brief"] = _duration(where, raw.get("brief", "5m"), "brief",
                             allow_zero=False)
    out["brief_cooldown"] = _duration(where, raw.get("brief_cooldown", "1h"),
                                      "brief_cooldown")
    if out["brief_cooldown"] <= out["brief"]:
        _fail(where, "brief_cooldown must be longer than brief, or a brief "
                     "override could be asked for again before it ends")
    out["max_duration"] = _duration(where, raw.get("max_duration", "12h"),
                                    "max_duration", allow_zero=False)
    out["max_shed_duration"] = _duration(
        where, raw.get("max_shed_duration", "7d"), "max_shed_duration",
        allow_zero=False)
    if out["max_shed_duration"] < out["max_duration"]:
        _fail(where, "max_shed_duration must be at least max_duration, "
                     "since an override that reduces load is the safer one")
    return out


def load_balance(node, loads):
    """The node's top balance tracker and its push, or None when its control
    block has none.

    `sources` names the monitored pack's highest cell, `cell_max`, and the
    spread between its highest and lowest cell, `cell_spread`, both on one
    device, so that one reading carries both. The cells pass when the highest
    is at least `top_volts` and the spread is under `spread_below`, in volts.
    Top balance is the cells passing for `hold` without a break. A gap longer
    than `stale_after` between two passing readings starts the hold again.

    `push`, when present, is what an operator can start to bring the pack to
    top balance. `limit` maps a load with a shed ladder to the level it is
    held at most at, in the words the override page gives that level (the
    start of the words is enough when it names one level only), or to "off".
    `auto_off` names loads with an auto_off block, which go off with the
    loads they follow while it runs. A push ends at top balance, or after
    `longest`. See monitoring/control/balance.py.

    None also when `loads` is empty: with no load to control the loop runs
    no tracker, so the page and the command line show none either.
    """
    raw = node.control.get("balance")
    if raw is None or not loads:
        return None
    where = "control balance"
    _only(where, raw, BALANCE_KEYS)
    _required(where, raw, "sources")
    named = raw["sources"]
    _only(where + " sources", named, set(BALANCE_SOURCES))
    _required(where + " sources", named, *BALANCE_SOURCES)
    devices = {device.name for device in node.devices if device.enabled}
    out = {key: _source("%s sources %s" % (where, key), named[key], devices)
           for key in BALANCE_SOURCES}
    if out["cell_max"]["device"] != out["cell_spread"]["device"]:
        _fail(where + " sources", "cell_max and cell_spread must be read from "
                                  "one device, so that each reading pairs a "
                                  "highest cell with the spread of the same "
                                  "moment")
    out["device"] = out["cell_max"]["device"]
    out["top_volts"] = _number(where, raw.get("top_volts", balance.TOP_VOLTS),
                               "top_volts")
    if not 2.0 <= out["top_volts"] <= 5.0:
        _fail(where, "top_volts is a cell voltage, from 2 to 5, found %r"
                     % (raw.get("top_volts"),))
    out["spread_below"] = _number(
        where, raw.get("spread_below", balance.SPREAD_BELOW), "spread_below")
    if not 0 < out["spread_below"] <= 0.1:
        _fail(where, "spread_below is in volts, above 0 and at most 0.1, "
                     "found %r" % (raw.get("spread_below"),))
    out["hold"] = _duration(where, raw.get("hold", balance.HOLD_SECONDS),
                            "hold", allow_zero=False)
    out["stale_after"] = _duration(
        where, raw.get("stale_after", balance.STALE_AFTER_SECONDS),
        "stale_after", allow_zero=False)
    if out["stale_after"] >= out["hold"]:
        _fail(where, "stale_after must be shorter than hold: a gap as long "
                     "as the hold would leave the whole hold unseen")
    # A push only reduces load, so it may last as long as an override that
    # only reduces load may.
    guarding = load_guard(node)
    out["push"] = _push(where, raw.get("push"), loads,
                        override.LONGEST_SHED if guarding is None
                        else guarding["max_shed_duration"])
    return out


def _push(where, raw, loads, longest_shed):
    """The balance block's push, or None when it has none."""
    if raw is None:
        return None
    where += " push"
    _only(where, raw, PUSH_KEYS)
    longest = _duration(where, raw.get("longest", balance.PUSH_SECONDS),
                        "longest", allow_zero=False)
    if longest > longest_shed:
        _fail(where, "longest is %gs, longer than an override that only "
                     "reduces load may last on this node (%gs)"
                     % (longest, longest_shed))
    limits = raw.get("limit", {})
    if not isinstance(limits, dict):
        _fail(where, "limit must map each load to the level it is held at "
                     "most at")
    limit = {}
    for name in sorted(limits, key=str):
        at = "%s limit %s" % (where, name)
        load = loads.get(name)
        if load is None or "shed_ladder" not in load:
            _fail(at, "names %r, which is not an enabled load with a shed "
                      "ladder" % (name,))
        words = limits[name]
        if isinstance(words, bool):
            _fail(at, "write \"off\" in quotes: YAML reads a bare off as "
                      "false")
        if not isinstance(words, str) or not words.strip():
            _fail(at, "must be the words for a level, or \"off\", found %r"
                      % (words,))
        if " ".join(words.split()).lower() == "off":
            limit[name] = {"level": None, "words": "Off"}
            continue
        choices = levels.choices(load["shed_ladder"])
        found = levels.find(words, choices)
        if found is None:
            _fail(at, "%r is not one of the levels for %s: %s" % (
                words, name, "; ".join(text for _, text in choices)))
        limit[name] = {"level": found[0], "words": found[1]}
    auto = raw.get("auto_off", [])
    if not isinstance(auto, list) or not all(
            isinstance(name, str) for name in auto):
        _fail(where, "auto_off must list loads")
    for name in auto:
        if not (loads.get(name) or {}).get("auto_off"):
            _fail(where, "auto_off names %r, which is not an enabled load "
                         "with an auto_off block" % (name,))
        if auto.count(name) > 1:
            _fail(where, "auto_off names %r more than once" % (name,))
    if not limit and not auto:
        _fail(where, "needs a limit or an auto_off, or it holds nothing back")
    return {"longest": longest, "limit": limit, "auto_off": list(auto)}


def _absolute(where, value, what):
    if not isinstance(value, str) or not value.startswith("/"):
        _fail(where, "%s must be an absolute path, found %r" % (what, value))
    return value


PAIR_WATCH_KEYS = {"bank", "pack", "stale_after", "min_amps",
                   "quiet_below_pct", "back_above_pct", "quiet_for",
                   "back_for"}


def load_pair_watch(node):
    """The node's watch on the packs that have no meter, or None when its
    control block has none.

    `bank` is the whole bank's current and `pack` the metered pack's, each a
    device and field. A reading older than `stale_after` (5 minutes by
    default) counts as none. The watch looks only while the bank carries at
    least `min_amps` (4 by default). The unmetered packs are quiet when they
    carry under `quiet_below_pct` of it (12) for `quiet_for` (20 minutes),
    and back when they carry `back_above_pct` (20) or more for `back_for`
    (5 minutes). See monitoring/control/pairwatch.py.
    """
    raw = node.control.get("pair_watch")
    if raw is None:
        return None
    where = "control pair_watch"
    _only(where, raw, PAIR_WATCH_KEYS)
    _required(where, raw, "bank", "pack")
    devices = {device.name for device in node.devices if device.enabled}
    bank = _source(where + " bank", raw["bank"], devices)
    pack = _source(where + " pack", raw["pack"], devices)
    if bank == pack:
        _fail(where, "bank and pack read the same field, so the share would "
                     "always be nothing")
    min_amps = _number(where, raw.get("min_amps", 4.0), "min_amps")
    if min_amps <= 0:
        _fail(where, "min_amps must be above 0, found %g" % min_amps)
    quiet_below = _number(where, raw.get("quiet_below_pct", 12.0),
                          "quiet_below_pct")
    back_above = _number(where, raw.get("back_above_pct", 20.0),
                         "back_above_pct")
    if not 0 < quiet_below < back_above <= 100:
        _fail(where, "needs 0 < quiet_below_pct < back_above_pct <= 100, "
                     "found %g and %g" % (quiet_below, back_above))
    times = {name: _duration(where, raw.get(name, default), name,
                             allow_zero=False)
             for name, default in (("stale_after", "5m"), ("quiet_for", "20m"),
                                   ("back_for", "5m"))}
    if times["back_for"] > times["quiet_for"]:
        _fail(where, "back_for must not be longer than quiet_for")
    if times["stale_after"] >= times["quiet_for"]:
        _fail(where, "stale_after must be shorter than quiet_for")
    if times["back_for"] < 240:
        _fail(where, "back_for must be at least 4m: the readings come about "
                     "once a minute, and a shorter stretch can never hold "
                     "enough of them to be judged")
    return {
        "bank": bank, "pack": pack, "min_amps": min_amps,
        "quiet_below_pct": quiet_below, "back_above_pct": back_above,
        "stale_after": times["stale_after"], "quiet_for": times["quiet_for"],
        "back_for": times["back_for"],
    }


ALERTS_KEYS = {"label", "flags", "server", "topic_file", "state_file",
               "retry_after"}


def load_alerts(node):
    """The node's phone alerts, or None when its control block has none.

    `label` starts every title, `flags` lists the published flags to alert
    on, each one a rule in control/alerts.py. The alert goes to `server`
    (https://ntfy.sh by default) on the topic held in `topic_file`, which
    is the channel's password and so is kept out of the node file. A post
    that fails is tried again after `retry_after` (10 minutes by default).
    `state_file` holds what was last sent. See monitoring/control/alerts.py.
    """
    raw = node.control.get("alerts")
    if raw is None:
        return None
    where = "control alerts"
    _only(where, raw, ALERTS_KEYS)
    _required(where, raw, "label", "flags")
    label = raw["label"]
    if (not isinstance(label, str) or not label.strip()
            or not label.isprintable() or not label.isascii()):
        _fail(where, "label must be printable ASCII text, found %r" % (label,))
    flags = raw["flags"]
    if not isinstance(flags, list) or not flags:
        _fail(where, "flags must be a list with at least one flag")
    known = sorted(alerts.RULES)
    for flag in flags:
        if not isinstance(flag, str) or flag not in alerts.RULES:
            _fail(where, "flag %r has no rule. Known: %s"
                  % (flag, ", ".join(known)))
    if len(set(flags)) != len(flags):
        _fail(where, "a flag is listed twice")
    server = raw.get("server", "https://ntfy.sh")
    if (not isinstance(server, str) or not server.startswith("https://")
            or len(server) <= len("https://") or not server.isprintable()
            or " " in server):
        _fail(where, "server must be an https:// address with a host, "
                     "found %r" % (server,))
    paths = {}
    for key, default in (("topic_file", "/etc/monitoring/ntfy-topic"),
                         ("state_file", "/var/lib/monitoring/alerts.json")):
        paths[key] = raw.get(key, default)
        if not isinstance(paths[key], str) or not os.path.isabs(paths[key]):
            _fail(where, "%s must be an absolute path, found %r"
                  % (key, paths[key]))
    if paths["topic_file"] == paths["state_file"]:
        _fail(where, "topic_file and state_file must be different files")
    retry = _duration(where, raw.get("retry_after", "10m"), "retry_after",
                      allow_zero=False)
    return {"label": raw["label"].strip(), "flags": list(flags),
            "server": server, "topic_file": paths["topic_file"],
            "state_file": paths["state_file"], "retry_after": retry}


def load_absorption(node, loads):
    """The node's charger absorption time manager, or None when its control
    block has none.

    `source` is the state of charge the manager reads, and it must be one
    a shed ladder reads, so the manager and the ladders never act on two
    figures. A reading older than `stale_after` (10 minutes by default)
    counts as none. `charger` names the vedirect device whose collector
    takes the requests. It must be resident, since a polled read carries
    out no request. Its `request_file` must be the block's, and its
    `record_file` is where that collector keeps the id it last handled.
    `switch_file` is the off switch and `state_file` the target kept across
    a restart. The four files must be different files, and none of them
    the overrides file or the top balance record. `long_hours`,
    `short_hours`, `long_below_pct` and `short_at_pct` are as
    absorption.resolve_settings reads them. The block
    needs a balance block, since a top balance due decides the target. See
    monitoring/control/absorption.py.
    """
    raw = node.control.get("absorption")
    if raw is None:
        return None
    where = "control absorption"
    _only(where, raw, ABSORPTION_KEYS)
    _required(where, raw, "source", "charger")
    devices = {device.name for device in node.devices if device.enabled}
    source = _source(where + " source", raw["source"], devices)
    ladders = []
    for name in sorted(loads):
        ladder = loads[name].get("shed_ladder")
        if ladder and ladder["source"] not in ladders:
            ladders.append(ladder["source"])
    if ladders and source not in ladders:
        _fail(where + " source", "reads %s.%s, and no shed ladder does. The "
              "manager reads the state of charge the ladders read (%s), so "
              "the two never act on different figures" % (
                  source["device"], source["field"],
                  ", ".join("%s.%s" % (s["device"], s["field"])
                            for s in ladders)))
    stale_after = _duration(where, raw.get("stale_after", "10m"),
                            "stale_after", allow_zero=False)
    if node.control.get("balance") is None:
        _fail(where, "needs a balance block: whether a top balance is due "
                     "decides the target, and without one it is never known")

    charger = raw["charger"]
    declared = {device.name: device for device in node.devices}
    device = declared.get(charger) if isinstance(charger, str) else None
    if device is None or not device.enabled:
        _fail(where, "charger names %r, which this node does not declare, or "
                     "which is declared and disabled. Its collector is the "
                     "one that carries out a request" % (charger,))
    if device.driver != "vedirect":
        _fail(where, "charger %r has to be a vedirect device, found driver %r"
                     % (charger, device.driver))
    if device.mode != "resident":
        _fail(where, "charger %r has to be in resident mode, found %r. Only "
                     "the resident collector carries out a request"
                     % (charger, device.mode))
    request_file = _absolute(where, raw.get("request_file",
                                            absorption.REQUEST_FILE),
                             "request_file")
    device_request = device.params.get("request_file")
    if (not isinstance(device_request, str)
            or os.path.normpath(device_request)
            != os.path.normpath(request_file)):
        _fail(where, "request_file is %r, and device %r reads %r. The "
                     "collector reads only its own request_file, so a "
                     "request left anywhere else is never carried out"
                     % (request_file, charger,
                        device.params.get("request_file")))
    record_file = _absolute(where + " charger", device.params.get(
        "record_file"), "the device's record_file")
    switch_file = _absolute(where, raw.get("switch_file",
                                           absorption.SWITCH_FILE),
                            "switch_file")
    state_file = _absolute(where, raw.get("state_file",
                                          absorption.STATE_FILE),
                           "state_file")
    named = [request_file, record_file, switch_file, state_file,
             files.SWITCHES, files.BALANCE]
    if len({os.path.normpath(path) for path in named}) != len(named):
        _fail(where, "request_file, the device's record_file, switch_file "
                     "and state_file must be four different files, and none "
                     "of them the overrides file %s or the top balance "
                     "record %s, found %s"
                     % (files.SWITCHES, files.BALANCE, ", ".join(named[:4])))
    try:
        settings = absorption.resolve_settings(
            {key: raw[key] for key in ABSORPTION_SETTINGS if key in raw})
    except ValueError as exc:
        _fail(where, str(exc))
    return {"source": source, "stale_after": stale_after, "charger": charger,
            "request_file": request_file, "record_file": record_file,
            "switch_file": switch_file, "state_file": state_file,
            "settings": settings}


def _ceiling(battery, margin):
    """The capacities behind the ceiling, or None when the battery block
    does not name exactly one monitored pack and a usable capacity for every
    pack.

    The pack reading the check follows is one pack's. With two monitored
    packs it could not say how full the second is, so no ceiling is drawn.
    """
    packs = battery.get("packs") if isinstance(battery, dict) else None
    if not isinstance(packs, list) or not packs:
        return None
    monitored = []
    others = 0.0
    for pack in packs:
        capacity = pack.get("capacity_ah") if isinstance(pack, dict) else None
        if (isinstance(capacity, bool)
                or not isinstance(capacity, (int, float))
                or not math.isfinite(capacity) or capacity <= 0):
            return None
        if pack.get("monitored") is True:
            monitored.append(float(capacity))
        else:
            others += float(capacity)
    if len(monitored) != 1:
        return None
    return {"monitored_ah": monitored[0], "others_ah": others,
            "margin_pct": margin}


def outputs(load):
    """The relays one load drives, as (relay name, pin, polarity).

    One for most loads. Two for an irrigation load: its inverter, under the
    load's name with ".inverter" added, and its pump, under the load's name.
    """
    if load["type"] == "sequenced_ac":
        return [(load["name"] + ".inverter", load["inverter"]["control_pin"],
                 load["inverter"]["polarity"]),
                (load["name"], load["pump"]["control_pin"],
                 load["pump"]["polarity"])]
    return [(load["name"], load["control_pin"], load["polarity"])]

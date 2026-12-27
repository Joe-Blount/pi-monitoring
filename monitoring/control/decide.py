"""What each load should be doing, as a function of what was measured.

No input and no output. Readings, the time, the switches and the previous
state go in; a decision per load and the next state come out. Everything that
is awkward to get right lives here, where a test can hold the clock still and
walk a battery down through every threshold in a few microseconds, rather than
in the loop that drives relays.

The ladder
----------
Each sheddable load carries its own ladder, so a second group of cameras with
different thresholds is a config addition rather than a change to this file.

A tier latches when its source has been below the tier's entry for a number of
consecutive readings, and unlatches when the source rises strictly above entry
plus the release margin. Entry is counted in readings rather than timed,
because the battery arrives every few minutes from the slow collector and a
dwell measured in seconds would be satisfied by a single sample.

**The load runs only while every latched tier permits it.** Not "the deepest
latched tier decides". With intersection, a deeper tier can only ever remove
running time, so the ladder cannot command more power at a lower state of
charge however the windows are later edited. Under
deepest-tier-decides, a window reaching past a shallower tier's permitted
period would do exactly that, and the only defence would be arithmetic about
solstices run against a config file.

Because tiers latch independently, the latched set is always a prefix of the
ladder: a deeper tier cannot be latched while a shallower one is not. That
holds only because the tiers are strictly descending and share one release
margin, which the spec enforces.

The floor
---------
A cell voltage below the floor sheds the load regardless of tier, schedule,
clock, override, the shedding switch, or any minimum run time. It is the one
rule with nothing above it, because a cell under its floor is not a judgment
call about convenience. It needs no clock, so it keeps working on a machine
that has no idea what day it is.

The floor takes a second opinion where one exists. The battery reading comes
over Bluetooth from a device that is routinely quiet for minutes, and a ladder
with one source hangs entirely on the least reliable thing on the node. Where
a second, independently wired source is declared as a peer, either can shed.
A source declared as a fallback speaks only while no peer can be read.

When the clock cannot be trusted
--------------------------------
Tiers whose schedule needs to know the time are suspended; tiers that are
simply "never run" still apply, and so does the floor. The resulting defaults
fall out of the wiring rather than from special cases here: the cameras are
wired so that de-energized means running, and irrigation so that de-energized
means off.

An override cannot be allowed to expire against a clock that may be wrong, so
while the clock is untrusted a force-off is honoured and a force-on is not.
Ignoring force-on costs nothing, because a load whose default is to run is
already running. A held level follows the same rule: while the clock is
untrusted only a level that includes a step that never runs is held.

An operator can also hold a sheddable load at one level of its ladder, which
runs it as though that many steps had latched, whatever the battery reads.
The floor still wins over it, as it does over every force.
"""

import collections
import math

from monitoring.control import guard
from monitoring.control import levels as level_words
from monitoring.control.balance import PUSH_BY, is_short

#: What a load is told to do, and why. The reason travels with the decision
#: because it is published: somebody looking at a dark camera deserves to see
#: which number turned it off.
Decision = collections.namedtuple(
    "Decision", "load connected tier reason_code reason decided_on")

#: Reason codes, published as numbers so an alert can match without parsing
#: text. Text says which number; the code says which kind of rule.
NONE = 0
STATE_OF_CHARGE = 1
FLOOR = 2
HOLDING_STALE = 3
OVERRIDE = 4
SHEDDING_DISABLED = 5
SCHEDULE_SUSPENDED = 6
NO_READING = 7
THERMAL = 8
REFUSED = 9

#: A decision the rules made and a timer has not let through yet. Its own
#: code because without it the published code describes the decision while
#: the relay sits in the opposite state: an alert matching "nothing is wrong"
#: would see a shed load, and one matching "shedding on state of charge"
#: would see a powered one. Only the free text explained it.
HELD_BY_TIMER = 10

#: An irrigation run that its start conditions refused, or a lockout.
RUN_REFUSED = 11

#: An irrigation run stopped as a failed start: the pump drew outside its
#: range, or no reading came to check it.
FAILED_START = 12

#: A load kept off because the loads it serves will stay off for a long while.
AUTO_OFF = 13


def _reading(readings, source, stale_after):
    """One field's value, or None when it cannot be trusted.

    A field missing from an otherwise fresh reading is not a zero and not a
    false. It is an absence, and a term with no reading is dropped from the
    test it appears in rather than counted against the load.
    """
    if not source:
        return None
    record = readings.get(source["device"])
    if not record:
        return None
    if record.get("age_seconds", float("inf")) > stale_after:
        return None
    value = record.get("fields", {}).get(source["field"])
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    # Not a number is not a reading. Every comparison against a NaN is
    # false, so one arriving here would look like a value clear of every
    # bound and would release a latched floor.
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _stamp(readings, source):
    """The reading's own identity, for telling a new sample from a re-read.

    The age a reader reports moves on every pass, so it cannot serve. What
    does not move is the monotonic moment the collector published the sample,
    which the reader carries through as ``taken_at``. Absent, this returns
    None and every pass counts, which is the behaviour of a reading that
    cannot say when it was taken.
    """
    if not source:
        return None
    record = readings.get(source["device"]) or {}
    return record.get("taken_at")


# -- the ladder -------------------------------------------------------------

def _source_key(source):
    return "%s.%s" % (source["device"], source["field"])


def _step_floor(ladder, readings, was_latched, latched_by):
    """Whether the floor is tripped, on what, and which source owns it.

    Each source carries its own bounds, because the sources are not in the
    same units. One is a cell voltage and the other a pack voltage, and a
    shared pair of bounds compares a healthy cell at 3.30 against a pack
    threshold of 12.6 and sheds forever.

    **Any source may latch the floor. Only the source that latched it may
    release it.** That asymmetry is the whole point of having two, and
    getting it wrong is self-reinforcing rather than merely wrong.

    A pack voltage cannot see one weak cell: a cell at 3.10 beside three at
    3.43 reads as a 13.39 V pack, comfortably clear of any pack bound. So if
    either source could release, a cell-tripped floor would be cleared by the
    pack the moment the battery radio went quiet, which it does routinely.
    And shedding this load removes most of the draw, so the pack voltage
    rises as a direct result of the shed. The floor would release, the load
    would reconnect onto the weak cell, the cell would sag, and the cycle
    would repeat for as long as the radio stayed quiet.

    **A source marked fallback is consulted only while no primary source can
    be read.** A pack voltage measured at the far end of the wiring sags
    with the load current, so as a peer of the cells it sheds a healthy bank
    each time a load starts. As a fallback it still covers the hours the
    battery radio is quiet, and among fallbacks the rules above hold as they
    do among peers.
    """
    floor = ladder.get("floor")
    if not floor:
        return False, None, None, None

    stale_after = ladder["stale_after"]
    seen = {}
    for source in floor["sources"]:
        seen[_source_key(source)] = (source,
                                     _reading(readings, source, stale_after))

    # A fallback speaks only while no primary can be read. With a primary
    # readable the fallbacks are set aside entirely, and a latch one of them
    # took while the primaries were quiet becomes the primaries' to judge.
    # It is released when every readable primary is clear of its restoring
    # bound. Otherwise the primary furthest short of its restoring bound
    # takes it over, measured in widths of its own band so that sources in
    # different units compare, and from then on the owner rules below apply
    # to it as to any latch a primary took. A primary has then been heard
    # short of clear, so a fallback must not release the latch if the
    # primary goes quiet again: the pack voltage rises because the load was
    # shed, not because the cells recovered.
    primaries = {key: entry for key, entry in seen.items()
                 if not entry[0].get("fallback", False)}
    if any(value is not None for _, value in primaries.values()):
        owner = seen.get(latched_by)
        if was_latched and owner is not None and owner[0].get("fallback"):
            short = [((value - source["restore_above"])
                      / (source["restore_above"] - source["shed_below"]),
                      key, source, value)
                     for key, (source, value) in primaries.items()
                     if value is not None
                     and value <= source["restore_above"]]
            if not short:
                return False, None, None, None
            _, key, source, value = min(short, key=lambda item: item[0])
            return True, value, source, key
        seen = primaries

    # Entry: any source below its own bound, and it becomes the source that
    # has to clear it.
    #
    # Ownership does not change hands while a latch is unresolved. If it
    # did, a cell-tripped floor could be handed to the pack source the
    # moment the pack also dipped, and the pack recovering would then clear
    # it with nothing having said the cell recovered. That is the same hole
    # the owner rule closes, reached by a different route.
    for key, (source, value) in seen.items():
        if value is not None and value < source["shed_below"]:
            if was_latched and latched_by is not None and key != latched_by:
                continue
            return True, value, source, key

    if not was_latched:
        return False, None, None, None

    owner = seen.get(latched_by)
    if owner is None:
        # The source that latched it is no longer declared at all, so nothing
        # can speak for it. Holding is the only honest answer.
        return True, None, None, latched_by

    source, value = owner
    if value is None:
        # The source that latched it has gone quiet. A floor holds until a
        # reading clears it, with no time limit, because the alternative is
        # releasing a shed on the strength of a radio going silent.
        return True, None, None, latched_by
    if value <= source["restore_above"]:
        # Readable, above its shedding bound, not yet clear of its restoring
        # one. Still latched, and on a live reading rather than a guess.
        return True, value, source, latched_by

    # The owner has cleared, so the latch it held is resolved. Before letting
    # the load back, every other source is asked afresh. This is not the
    # transfer the entry loop refuses: that one hands an unresolved latch to
    # a source that cannot speak for the one that tripped it, while this is a
    # new latch, taken because a source that can speak for itself is under
    # its own bound right now.
    #
    # Without it the load reconnects for exactly one pass and sheds again on
    # the next, because the entry loop would then see that source and latch.
    # One pass is one loop interval, and on a camera or recorder branch that
    # is a power cycle onto a bank the pack source says is below its floor.
    # The timers cannot absorb it either, since the floor is exempt from
    # them.
    for key, (other, reading) in seen.items():
        if key == latched_by:
            continue
        if reading is not None and reading < other["shed_below"]:
            return True, reading, other, key
    return False, None, None, None


def _step_tiers(ladder, value, mono_now, latched, below_counts, above_since,
                is_new_reading=True):
    """Advance each tier's latch independently.

    `value` is None when the source is not readable, in which case every
    latch is held exactly as it was and every counter is cleared: the battery
    judgment has become unknowable, so it stops moving rather than drifting
    in either direction. Clearing the counters means a reading either side of
    a stale gap does not count as two in a row, which it is not: consecutive
    has to mean consecutive or the requirement is no requirement at all.

    Entry is counted in readings and release is timed. They are deliberately
    different. Entry guards against one glitched sample latching a tier whose
    release is fifteen points away, and a count does that whatever rate the
    sensor arrives at. Release guards against restoring on a charging spike,
    which is a thing that lasts seconds regardless of how many readings land
    inside it, so it is held off by the clock.

    `is_new_reading` false means this pass is looking at a sample an earlier
    pass already counted, so only the counting is suppressed. The timed side
    keeps running, because a dwell that stopped between samples would hold a
    schedule the battery has climbed out of for as long as the radio stayed
    quiet.
    """
    latched = dict(latched)
    counts = dict(below_counts)
    since = dict(above_since)
    if value is None:
        return latched, {}, {}

    needed = ladder["enter_after_readings"]
    margin = ladder["release_margin_pct"]
    dwell = ladder["restore_dwell"]
    for index, tier in enumerate(ladder["tiers"]):
        key = str(index)
        entry = tier["below_pct"]
        if value < entry:
            # Counted only once per reading. The loop runs every ten seconds
            # and the battery answers every few minutes, so counting passes
            # would let one sample satisfy a requirement for two and latch a
            # tier whose release is fifteen points and a dwell away. A
            # sample that was simply wrong would then hold the cameras on a
            # lower schedule until the pack genuinely recovered, which for a
            # wrong sample is never.
            if is_new_reading:
                counts[key] = counts.get(key, 0) + 1
            since.pop(key, None)
            if counts.get(key, 0) >= needed:
                latched[key] = True
        else:
            if is_new_reading:
                counts[key] = 0
            if value > entry + margin:
                first = since.setdefault(key, mono_now)
                if mono_now - first >= dwell:
                    latched[key] = False
            else:
                since.pop(key, None)
    return latched, counts, since


def permitted_at(schedule, when, suns):
    """Whether one schedule allows a load to run at `when`.

    Public because it has a second caller: the command line prints a preview
    of the day's permitted periods. A preview computed by a second copy of
    this arithmetic is a preview that can disagree with the controller, and
    an operator comparing the two has no way to tell which one the relay will
    follow. There is one evaluator for that reason.

    Takes no clock-trust flag and no dwell. Those belong to the decision
    around it, not to the question of what a schedule says about a moment.
    """
    kind = schedule["type"]
    if kind == "never":
        return False
    if kind == "clock":
        start, end = schedule["on_from"], schedule["on_to"]
        minute = when.hour * 60 + when.minute
        if start <= end:
            return start <= minute < end
        # Wraps midnight, so the permitted period is the union of the two
        # ends of the day rather than the gap between them.
        return minute >= start or minute < end
    if kind == "solar":
        # Every window is tried against each day's events, not just today's.
        # A window is an offset from an event, so one reaching far enough
        # past sunset belongs partly to the next calendar day, and the hour
        # after midnight is inside a window anchored on yesterday. Checking
        # today alone silently clips that tail, and the shipped offset of one
        # hour is only one edit away from reaching it.
        for day in suns:
            for window in schedule["on_windows"]:
                begin = day[window["from"][0]] + window["from"][1]
                finish = day[window["to"][0]] + window["to"][1]
                if begin <= when < finish:
                    return True
        return False
    raise AssertionError("unknown schedule type %r" % kind)


def _permits(tier, now, suns, clock_trusted):
    """Whether one latched tier allows the load to run now.

    Returns None when the tier cannot be judged, which happens only when its
    schedule needs a clock and the clock is not trustworthy. The caller then
    drops the tier from the intersection rather than guessing either way.
    """
    schedule = tier["schedule"]
    if schedule["type"] == "never":
        # Needs no clock, so it survives a machine that does not know the
        # date.
        return False
    if not clock_trusted:
        return None
    return permitted_at(schedule, now, suns)


def ladder_decision(name, spec, readings, now, mono_now, suns, clock_trusted,
                    state):
    """Decide one sheddable load. Returns (Decision, new state)."""
    ladder = spec["shed_ladder"]
    was = state.get("floor_latched", False)
    floor_latched, floor_value, floor_source, floor_owner = _step_floor(
        ladder, readings, was, state.get("floor_latched_by"))

    value = _reading(readings, ladder["source"], ladder["stale_after"])

    # Whether this is a reading the ladder has not already counted. The
    # collectors stamp each one when the device answered, so the stamp is
    # the reading's identity: the same stamp twice is one sample seen twice.
    stamp = _stamp(readings, ladder["source"])
    fresh = stamp is None or stamp != state.get("counted_stamp")

    latched, counts, since = _step_tiers(
        ladder, value, mono_now, state.get("latched", {}),
        state.get("below", {}), state.get("above_since", {}),
        is_new_reading=fresh)

    new_state = dict(state)
    if fresh and stamp is not None:
        new_state["counted_stamp"] = stamp
    new_state["latched"] = latched
    new_state["below"] = counts
    new_state["above_since"] = since
    new_state["floor_latched"] = floor_latched
    new_state["floor_latched_by"] = floor_owner

    if floor_latched:
        if floor_value is None:
            reason = ("holding the floor with nothing readable to clear it")
        elif floor_value < floor_source["shed_below"]:
            reason = "%s=%.3f below the %.3f floor" % (
                floor_source["field"], floor_value,
                floor_source["shed_below"])
        else:
            # Between the two bounds. Saying it is below the shedding bound
            # here would assert a comparison that is false, and an operator
            # checking it against the dashboard would doubt the sensor.
            reason = "%s=%.3f has not cleared the %.3f restoring bound" % (
                floor_source["field"], floor_value,
                floor_source["restore_above"])
        return (Decision(name, False, _depth(latched), FLOOR, reason,
                         floor_value),
                new_state)

    active = [tier for index, tier in enumerate(ladder["tiers"])
              if latched.get(str(index))]
    if not active:
        field = ladder["source"]["field"]
        pending = [(index, tier) for index, tier in enumerate(ladder["tiers"])
                   if value is not None and value < tier["below_pct"]]
        if value is None:
            reason = "no threshold latched"
        elif pending:
            index, tier = pending[-1]
            reason = ("%s=%.1f below %g%%; %d of %d readings needed to "
                      "confirm" % (field, value, tier["below_pct"],
                                   counts.get(str(index), 0),
                                   ladder["enter_after_readings"]))
        else:
            reason = "%s=%.1f above every threshold" % (field, value)
        return (Decision(name, True, 0, NONE if value is not None
                         else HOLDING_STALE, reason, value),
                new_state)

    suspended = False
    for tier in active:
        verdict = _permits(tier, now, suns, clock_trusted)
        if verdict is None:
            suspended = True
            continue
        if not verdict:
            where = "below %d%%" % tier["below_pct"]
            if value is None:
                reason = "holding %s on a stale reading" % where
                code = HOLDING_STALE
            else:
                reason = "%s=%.1f %s" % (
                    ladder["source"]["field"], value, where)
                code = STATE_OF_CHARGE
            return (Decision(name, False, _depth(latched), code, reason,
                             value),
                    new_state)

    if suspended:
        return (Decision(name, True, _depth(latched), SCHEDULE_SUSPENDED,
                         "a schedule is latched but the clock is not "
                         "trustworthy, so it is not applied", value),
                new_state)

    code = HOLDING_STALE if value is None else STATE_OF_CHARGE
    return (Decision(name, True, _depth(latched), code,
                     "every latched schedule permits it now", value),
            new_state)


def _depth(latched):
    """How many tiers are latched, which is the published shed level."""
    return sum(1 for value in latched.values() if value)


def fan_decision(name, spec, readings, state):
    """Decide one CPU fan. Returns (Decision, new state).

    Runs at or above the upper bound, stops at or below the lower, and
    between them does whatever it last decided. A fan that has had a reading
    and loses it runs: a small fan costs a fraction of an amp, and a chip
    nobody can see is the one that throttles.

    A fan that has never had a reading stays off, which is where its pin
    already is. The loop drives nothing until a reading informs a decision,
    and after a boot the controller's first pass usually comes before the
    first temperature. Deciding on there would start the run timer on a
    drive that never went out, and the first cold reading would then be held
    on by it.
    """
    value = _reading(readings, spec["source"], spec["stale_after"])
    field = spec["source"]["field"]
    new_state = dict(state)
    if value is None:
        if not state.get("informed"):
            return (Decision(name, False, 0, NO_READING,
                             "no %s yet, so the fan stays off" % field,
                             None),
                    new_state)
        new_state["fan_on"] = True
        return (Decision(name, True, 0, NO_READING,
                         "no fresh %s, so the fan runs" % field, None),
                new_state)
    new_state["informed"] = True
    if value >= spec["run_above_f"]:
        running = True
        reason = "%s=%.1f at or above %.1f" % (field, value,
                                               spec["run_above_f"])
    elif value <= spec["stop_below_f"]:
        running = False
        reason = "%s=%.1f at or below %.1f" % (field, value,
                                               spec["stop_below_f"])
    else:
        running = bool(state.get("fan_on", False))
        reason = "%s=%.1f between %.1f and %.1f, so the fan stays %s" % (
            field, value, spec["stop_below_f"], spec["run_above_f"],
            "on" if running else "off")
    new_state["fan_on"] = running
    return Decision(name, running, 0, THERMAL, reason, value), new_state


def _forget_dwell(new_state):
    """Nothing is waiting to change, so the next wish starts its dwell afresh."""
    new_state.pop("change_since", None)
    new_state.pop("change_to", None)


def _dwell_is_over(state, new_state, wanted, dwell, mono_now):
    """Whether a change has been wanted, unbroken, for as long as its dwell."""
    since = state.get("change_since")
    if (state.get("change_to") is not wanted
            or not isinstance(since, (int, float)) or isinstance(since, bool)):
        since = mono_now
    new_state["change_since"] = since
    new_state["change_to"] = wanted
    return mono_now - since >= dwell


def vent_fan_decision(name, spec, readings, mono_now, state):
    """Decide one vent fan. Returns (Decision, new state).

    Runs when the inside is warm and the outside is cooler by enough to help,
    and stops when either stops being true. Between its conditions it does
    whatever it last decided. Each change waits out a dwell, with its condition
    holding throughout, so one odd reading or a gust does not start the fan.

    With either temperature missing it stops: nothing can say the outside air
    is cooler, and a warm blind for an afternoon costs little. A fan that has
    never had both readings stays off with its pin untouched, as a CPU fan does.
    """
    inside = _reading(readings, spec["inside"], spec["stale_after"])
    outside = _reading(readings, spec["outside"], spec["stale_after"])
    new_state = dict(state)
    if inside is None or outside is None:
        missing = spec["inside" if inside is None else "outside"]["device"]
        _forget_dwell(new_state)
        return (Decision(name, False, 0, NO_READING,
                         "no fresh reading from %s, so the fan stays off"
                         % missing, None),
                new_state)
    new_state["informed"] = True
    cooler_by = inside - outside
    floor = spec["outside_below_f"]
    # What the timers last let through, not what this function last asked for.
    # A wish held back by a minimum off time has not happened, so the condition
    # must still be true when the timer lets it go.
    running = bool(state.get("commanded", False))
    summary = "inside %.1f, outside %.1f" % (inside, outside)
    if (inside <= spec["inside_below_f"]
            or cooler_by <= spec["outside_cooler_by_less_than_f"]
            or (floor is not None and outside <= floor)):
        wanted, dwell = False, spec["stop_dwell"]
    elif (inside >= spec["inside_above_f"]
          and cooler_by >= spec["outside_cooler_by_f"]):
        wanted, dwell = True, spec["run_dwell"]
    else:
        wanted, dwell = running, 0.0
    if wanted == running:
        _forget_dwell(new_state)
        word = "on" if running else "off"
        return (Decision(name, running, 0, THERMAL,
                         "%s, so the fan stays %s" % (summary, word), inside),
                new_state)
    if not _dwell_is_over(state, new_state, wanted, dwell, mono_now):
        word = "on" if wanted else "off"
        return (Decision(name, running, 0, THERMAL,
                         "%s, waiting out the dwell to turn %s" % (summary,
                                                                   word),
                         inside),
                new_state)
    word = "on" if wanted else "off"
    return (Decision(name, wanted, 0, THERMAL,
                     "%s, so the fan turns %s" % (summary, word), inside),
            new_state)


# -- battery heating ---------------------------------------------------------

#: How long a stretch of running time is kept: past the longest local day, which
#: has 25 hours in it when the clocks go back.
_RUN_RECORD_SECONDS = 26 * 3600.0

_DAY_SECONDS = 86400.0

#: How far a forecast's sunrise may sit from the one being planned for. The two
#: are computed differently, and they differ by minutes on the right morning and
#: by a day on the wrong one.
_FORECAST_SUNRISE_TOLERANCE = 3600.0


def _heating_runs(state, mono_now):
    """Each stretch of running time as [start, end], up to this moment.

    On the monotonic clock, so a wall clock stepping by hours moves none of
    them. Kept as stretches rather than a total, because one store then answers
    both questions the cap asks: how much since local midnight, and how much in
    the last 24 hours when there is no trustworthy midnight. It also means a
    clock that comes good partway through a day counts what already ran.

    The start of a stretch is the moment the timers recorded for the change, so
    a stretch is whatever was commanded, for whatever reason, including an
    operator's force. A restart in the middle of one ends it where the last pass
    saw it, and running time picks up again from this pass: stopping the
    controller releases the relay, and that gap heated nothing. `restarted` is
    how the loop says so, because a gap between passes cannot tell a restart from
    a long loop interval with the relay held on throughout.
    """
    runs = [list(run) for run in state.get("runs", [])
            if run[1] > mono_now - _RUN_RECORD_SECONDS]
    since = state.get("since")
    if state.get("commanded") is True and isinstance(since, (int, float)):
        if state.get("restarted"):
            runs.append([mono_now, mono_now])
        elif runs and runs[-1][0] >= since:
            runs[-1][1] = mono_now
        else:
            runs.append([since, mono_now])
    return runs


def _heating_cap(spec, runs, now, mono_now, clock_trusted):
    """Words saying the day's running time is used up, or None."""
    if clock_trusted:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        began = mono_now - (now.timestamp() - midnight.timestamp())
        span = "this local day"
    else:
        began = mono_now - _DAY_SECONDS
        span = "the last 24 hours, with no trustworthy date"
    used = sum(max(0.0, end - max(start, began)) for start, end in runs)
    if used >= spec["max_run_per_day"]:
        return "max_run_per_day of %.0f minutes is used up over %s" % (
            spec["max_run_per_day"] / 60.0, span)
    return None


def _heating_limit(spec, runs, now, mono_now, clock_trusted, running):
    """What stops the heat from running this pass, in words, or None."""
    cap = _heating_cap(spec, runs, now, mono_now, clock_trusted)
    if cap:
        return cap
    if not running and runs:
        waiting = spec["cooldown"] - (mono_now - runs[-1][1])
        if waiting > 0:
            return "%.0fs of cooldown remain" % waiting
    return None


def _preheat_refusal(spec, readings, now, suns, clock_trusted):
    """Which gate stops a preheat, in words, or None when they all pass.

    Each gate covers its own way of spending charge on a morning that does not
    pay it back. The sun times cannot be placed on an untrusted clock. Low or
    unknown charge is what the sun was meant to fix. With no belief in the
    forecast, the bank is spent on the chance of sun, so missing means no.
    """
    preheat = spec.get("preheat")
    if not preheat:
        return "no preheat is set up"
    if not clock_trusted:
        return "no preheat without a trustworthy clock"
    planned = [day["sunrise"] for day in suns
               if day["sunrise"] - preheat["lead"] <= now < day["sunrise"]]
    if not planned:
        return "outside the preheat window"
    lowest = None
    for source in preheat["soc_sources"]:
        value = _reading(readings, source, preheat["soc_stale_after"])
        if value is None:
            return "no preheat without a fresh charge reading from %s" % (
                source["device"],)
        lowest = value if lowest is None else min(lowest, value)
    if lowest <= preheat["soc_above_pct"]:
        return "no preheat with the lowest charge %.1f not above %.1f" % (
            lowest, preheat["soc_above_pct"])
    wm2 = _reading(readings, preheat["forecast_source"],
                   preheat["forecast_stale_after"])
    if wm2 is None:
        return "no preheat without a fresh forecast"
    about = _reading(readings,
                     {"device": preheat["forecast_source"]["device"],
                      "field": "sunrise_epoch"},
                     preheat["forecast_stale_after"])
    if about is None or (abs(about - planned[0].timestamp())
                         > _FORECAST_SUNRISE_TOLERANCE):
        return "no preheat on a forecast about a different morning"
    if wm2 <= preheat["forecast_above_wm2"]:
        return "no preheat with a forecast of %.0f W/m2 not above %.0f" % (
            wm2, preheat["forecast_above_wm2"])
    return None


def _heating_wish(spec, coldest, volts, running, readings, now, suns,
                  clock_trusted):
    """What the temperature and the gates ask for, given a temperature to trust.

    Returns whether to heat, the reason code and the reason.
    """
    low, high = spec["coldest_below_f"], spec["coldest_above_f"]
    if coldest >= high:
        return (False, THERMAL,
                "coldest %.1f at or above %.1f, so no heat" % (coldest, high))
    if coldest > low and not running:
        return (False, THERMAL, "coldest %.1f between %.1f and %.1f, so the "
                                "heat stays off" % (coldest, low, high))
    summary = ("coldest %.1f at or below %.1f" % (coldest, low) if coldest <= low
               else "coldest %.1f between %.1f and %.1f, so the heat stays on"
               % (coldest, low, high))
    production = spec["production"]
    field = production["source"]["field"]
    if volts is not None and volts > production["above_volts"]:
        return (True, THERMAL, "%s, %s=%.1f above %g" % (
            summary, field, volts, production["above_volts"]))
    if volts is None:
        return (True, NO_READING, "%s, and no fresh %s, so heating on "
                                  "temperature alone" % (summary, field))
    refusal = _preheat_refusal(spec, readings, now, suns, clock_trusted)
    if refusal is None:
        return True, THERMAL, "%s, preheating before sunrise" % summary
    return (False, THERMAL, "%s, but %s=%.1f not above %g, and %s" % (
        summary, field, volts, production["above_volts"], refusal))


def _heating_fallback(spec, temperatures, volts):
    """What to do with no temperature to trust.

    Returns whether to heat and the reason, or None for the heater's answer when
    there is nothing at all to wait on.
    """
    if temperatures:
        why = "sensors disagree by %.1f F, more than %.1f" % (
            max(temperatures) - min(temperatures), spec["max_disagreement_f"])
    else:
        why = "no fresh temperature"
    production = spec["production"]
    field = production["source"]["field"]
    if spec["on_stale_data"] == "deny":
        return None, "%s, and on_stale_data says not to heat without one" % why
    if volts is None:
        if temperatures:
            return None, "%s and no fresh %s, so the heat is off" % (why, field)
        return True, "%s and no fresh %s, so heating by default" % (why, field)
    if volts > production["above_volts"]:
        return True, "%s, so heating on production alone, %s=%.1f" % (
            why, field, volts)
    return False, "%s, and %s=%.1f not above %g" % (
        why, field, volts, production["above_volts"])


def _charge_floor(spec, readings, volts, temperatures, wanted, reason):
    """Hold the heat back while the bank is low, unless it is plainly needed.

    Below the floor, heat has to be confirmed: temperatures that are fresh and
    agree, cold enough to heat, with panel voltage above its threshold. Anything
    short of that, a fallback or a preheat included, would spend charge on a
    guess. A charge reading that cannot be read does not hold the heat back.
    """
    floor = spec["charge_floor"]
    charge = [value for value in (
        _reading(readings, source, floor["stale_after"])
        for source in floor["sources"]) if value is not None]
    if not charge or min(charge) >= floor["below_pct"]:
        return wanted, reason
    agreed = (temperatures and max(temperatures) - min(temperatures)
              <= spec["max_disagreement_f"])
    if (agreed and volts is not None
            and volts > spec["production"]["above_volts"]):
        return wanted, reason
    return False, ("%s, but the lowest charge %.1f is below %g and the heat is "
                   "not confirmed by good temperatures and panel voltage" % (
                       reason, min(charge), floor["below_pct"]))


def heating_decision(name, spec, readings, now, mono_now, suns, clock_trusted,
                     state):
    """Decide one battery heater. Returns (Decision, next state).

    The rules, in the order they apply:

    A hard stop, on any fresh sensor at the limit, which nothing else in here
    or above here gets past. `hard_stop` in the state says so, because the
    timers and an operator's force are decided around this function and a
    reason code is a poor thing to key an exemption on. It holds until the
    sensor that tripped it reads below the limit. A sensor that goes quiet while
    hot has not said it cooled, and without the hold it would simply drop out
    and let the fallback heat again. A reboot clears the hold.

    The coldest fresh sensor against two bounds, in the band between which the
    heater carries on with what was last commanded. What was commanded, not
    what was asked for: a wish a timer is holding back has not happened. To
    heat, it also needs production, or else every gate of a preheat.

    With no temperature to trust, which is every sensor stale or two of them too
    far apart, it heats on production alone. That is the dumb heater this
    replaces, the snap-disc cutout bounds it, and refusing would let a flaky
    radio cost a winter of charging. A hard stop still applies to any sensor that
    is reading. With no production reading, a cold pack heats on temperature
    alone, and with no temperature at all it heats by default. Sensors that
    disagree and no production reading to settle it leave the heat off.

    Below the charge floor, if the spec has one, none of that applies unless the
    heat is confirmed by good temperatures and panel voltage.

    Heat with no draw behind it is normal, because the tape carries a thermostat
    of its own, so nothing here asks whether the heater is drawing anything.

    A cap on running time and a cooldown stop any of these from starting, and
    the cap ends a run at once, past the dwell and the minimum run. Both are measured from state
    that a reboot loses, which at worst costs one more day's allowance.
    """
    new_state = dict(state)
    new_state.pop("hard_stop", None)
    new_state.pop("cap_stop", None)
    runs = _heating_runs(state, mono_now)
    new_state["runs"] = runs
    new_state.pop("restarted", None)
    fresh = [_reading(readings, source, spec["stale_after"])
             for source in spec["sources"]]
    temperatures = [value for value in fresh if value is not None]
    running = state.get("commanded") is True

    limit = spec["any_sensor_above_f"]
    tripped = set(state.get("hot_sensors", []))
    for source, value in zip(spec["sources"], fresh):
        label = "%s.%s" % (source["device"], source["field"])
        if value is not None:
            if value >= limit:
                tripped.add(label)
            else:
                tripped.discard(label)
    new_state["hot_sensors"] = sorted(tripped)
    if tripped:
        _forget_dwell(new_state)
        new_state["hard_stop"] = True
        new_state["informed"] = True
        hottest = max(temperatures) if temperatures else None
        if hottest is not None and hottest >= limit:
            reason = "a sensor at %.1f is at or above the %.1f hard stop" % (
                hottest, limit)
        else:
            reason = ("%s reached the %.1f hard stop and has not read below it "
                      "since" % (", ".join(sorted(tripped)), limit))
        return Decision(name, False, 0, THERMAL, reason, hottest), new_state

    production = spec["production"]
    volts = _reading(readings, production["source"], production["stale_after"])
    if (temperatures and max(temperatures) - min(temperatures)
            <= spec["max_disagreement_f"]):
        decided_on = min(temperatures)
        wanted, code, reason = _heating_wish(
            spec, decided_on, volts, running, readings, now, suns, clock_trusted)
    else:
        decided_on = volts
        code = NO_READING
        wanted, reason = _heating_fallback(spec, temperatures, volts)
    if decided_on is not None:
        new_state["informed"] = True
    if wanted and spec.get("charge_floor"):
        wanted, reason = _charge_floor(
            spec, readings, volts, temperatures, wanted, reason)

    if running:
        cap = _heating_cap(spec, runs, now, mono_now, clock_trusted)
        if cap:
            _forget_dwell(new_state)
            new_state["cap_stop"] = True
            return (Decision(name, False, 0, HELD_BY_TIMER,
                             "%s; %s" % (reason, cap), decided_on),
                    new_state)

    if wanted is None:
        # Nothing to go on, so no dwell for a condition to hold throughout.
        _forget_dwell(new_state)
        return Decision(name, False, 0, code, reason, decided_on), new_state

    if wanted:
        limit = _heating_limit(spec, runs, now, mono_now, clock_trusted, running)
        if limit:
            _forget_dwell(new_state)
            return (Decision(name, False, 0, HELD_BY_TIMER,
                             "%s; %s" % (reason, limit), decided_on),
                    new_state)

    if wanted == running:
        _forget_dwell(new_state)
        return Decision(name, running, 0, code, reason, decided_on), new_state
    dwell = spec["heat_dwell"] if wanted else spec["stop_dwell"]
    if not _dwell_is_over(state, new_state, wanted, dwell, mono_now):
        return (Decision(name, running, 0, code,
                         "%s; waiting out the dwell to turn %s" % (
                             reason, "on" if wanted else "off"), decided_on),
                new_state)
    return Decision(name, wanted, 0, code, reason, decided_on), new_state


# -- a load that follows others off ------------------------------------------

#: How far ahead the cameras' hours are read, and the steps of the first pass.
_LOOK_AHEAD = 3 * 86400
_COARSE = 300
_FINE = 60


def _runs_at(name, spec, state, switches, when, suns):
    """Whether a ladder load would run at `when`, if what holds it now held.

    What holds it is the tiers latched now, and an operator's force or held
    level for as long as that lasts. The battery is not forecast, and neither
    are the timers and the floor, so this answers what the hours say.
    """
    entry = (switches.get("loads") or {}).get(name)
    stamp = when.timestamp()
    live = False
    if isinstance(entry, dict):
        expires = entry.get("expires_epoch")
        live = (isinstance(expires, (int, float))
                and not isinstance(expires, bool) and stamp < expires)
        if live and entry.get("force") in ("on", "off"):
            return entry["force"] == "on"
    tiers = spec["shed_ladder"]["tiers"]
    # With shedding off the battery gives the load every hour, and a held
    # level is measured against that, as the decision does.
    latched = ((state or {}).get("latched") or {}
               if switches.get("shedding_enabled", True) else {})
    active = [tier for index, tier in enumerate(tiers)
              if latched.get(str(index))]
    if (isinstance(entry, dict) and live and entry.get("force") == "level"
            and level_words.valid(entry.get("level"), tiers)
            and entry.get("bound", "exactly") in ("exactly", "at_least",
                                                  "at_most")):
        held = (entry["level"], entry.get("bound", "exactly"))
        if _binds(held, _depth(latched)):
            active = tiers[:held[0]]
    return all(permitted_at(tier["schedule"], when, suns)
               for tier in active)


def _followed_switches(switches, follows, states, blocked, charge_known):
    """The switches as the loads a load follows read them: without an
    override that adds load which the guard drops for that load."""
    if not blocked:
        return switches
    for name in follows:
        held = states.get(name) or {}
        if (not charge_known and held.get("commanded") is True
                and not held.get("override_ignored")):
            # Kept as it was through a gap in the charge readings, when its
            # override was in effect before the gap.
            continue
        switches, _ = _strip_expanding(switches, [name],
                                       _depth(held.get("latched") or {}))
    return switches


def _push_lets_run(push, name, spec, when, suns, switches):
    """Whether a running push lets a load run at `when`, as _apply_push asks
    it on the pass at that time. After the push's end it holds nothing, and
    it never holds a load against a short force on."""
    if (push is None or name not in push["limit"]
            or when.timestamp() >= push["ends_epoch"]
            or is_short((switches.get("loads") or {}).get(name),
                        when.timestamp())):
        return True
    level = push["limit"][name]
    return level is not None and all(
        permitted_at(tier["schedule"], when, suns)
        for tier in spec["shed_ladder"]["tiers"][:level])


def auto_off_window(spec, specs, states, switches, now, suns, push=None):
    """The stretch in which a load that follows others is kept off, or None.

    The load follows the loads in spec["auto_off"]["follows"]. While none of
    them runs, they are off together, and when that stretch is longer than
    min_gap the load is off for it, from `lead` after the last one goes off to
    `lead` before the first one comes back. Returns (start, end) as epochs
    with now between them, where end is None when nothing brings them back
    within the look ahead.

    `push` is a running push to top balance, or None. A load it limits runs
    at a time only when the rest of the rules run it and the push's level
    lets it, so the hours an override gives it end where the push's limit
    does, whichever ends first.
    """
    rule = spec["auto_off"]
    follows = [name for name in rule["follows"] if name in specs]
    if not follows or not suns:
        return None

    def runs(stamp):
        when = now.fromtimestamp(stamp, now.tzinfo)
        return any(_runs_at(name, specs[name], states.get(name), switches,
                            when, suns)
                   and _push_lets_run(push, name, specs[name], when, suns,
                                      switches)
                   for name in follows)

    here = now.timestamp() // _FINE * _FINE
    if runs(here):
        return None
    # Solar windows are known as far as the last event given.
    known = max(day["sunset"].timestamp() for day in suns)
    ahead = min(here + _LOOK_AHEAD, known)
    # The last minute at which one of them ran, looking back as far as it
    # takes to know the stretch is long enough.
    back = rule["min_gap"] + rule["lead"]
    began = None
    stamp = here - _FINE
    while stamp >= here - back:
        if runs(stamp):
            began = stamp + _FINE
            break
        stamp -= _FINE
    # The first minute at which one of them runs again: a coarse pass finds
    # the step that holds it, and a fine one the minute.
    ends = None
    stamp = here + _COARSE
    while stamp <= ahead:
        if runs(stamp):
            ends = stamp - _COARSE
            while not runs(ends):
                ends += _FINE
            break
        stamp += _COARSE
    first = began if began is not None else here - back
    if ends is not None and ends - first <= rule["min_gap"]:
        return None
    start = first + rule["lead"]
    finish = None if ends is None else ends - rule["lead"]
    if now.timestamp() < start or (finish is not None
                                   and now.timestamp() >= finish):
        return None
    return start, finish


# -- the switches an operator holds -----------------------------------------

def _override(name, switches, now, clock_trusted):
    """An operator's force for this load, or None.

    Expired overrides are gone. An override with no expiry would be the one
    somebody set during a hunt and forgot, so the CLI refuses to write one,
    and an absent expiry here is treated as expired rather than as forever.

    While the clock is untrusted a force-off still applies and a force-on does
    not. The asymmetry is deliberate and both halves are in the safe
    direction: an expiry cannot be judged against a clock that may be wrong,
    and the load whose default is to run is already running.
    """
    entry = (switches.get("loads") or {}).get(name)
    if not isinstance(entry, dict):
        return None
    force = entry.get("force")
    if force not in ("on", "off"):
        return None
    expires = entry.get("expires_epoch")
    if (not isinstance(expires, (int, float)) or isinstance(expires, bool)
            or not math.isfinite(expires)):
        return None
    if not clock_trusted:
        return "off" if force == "off" else None
    if now.timestamp() >= float(expires):
        return None
    return force


def _held_level(name, spec, switches, now, clock_trusted):
    """The level an operator holds this ladder load at, and how it binds, or
    None.

    A level is the number of steps latched, so holding one runs the load as
    though the battery had latched that many steps. It binds exactly, or as
    a floor on service ("at_least": never deeper than this level) or a cap
    ("at_most": never shallower). It ends at its expiry like any force, and
    an entry with no readable expiry or a level this ladder does not have
    holds nothing.

    While the clock is untrusted only a level that includes a step that
    never runs is held, and never as a minimum. That is the same half of the
    rule a force off gets: an expiry cannot be judged against a clock that
    may be wrong, a level whose hours need the clock could not be placed in
    any case, and a minimum adds load, which is the half that is refused.
    """
    entry = (switches.get("loads") or {}).get(name)
    if not isinstance(entry, dict) or entry.get("force") != "level":
        return None
    level = entry.get("level")
    tiers = spec["shed_ladder"]["tiers"]
    if not level_words.valid(level, tiers):
        return None
    bound = entry.get("bound", "exactly")
    if bound not in ("exactly", "at_least", "at_most"):
        return None
    expires = entry.get("expires_epoch")
    if (not isinstance(expires, (int, float)) or isinstance(expires, bool)
            or not math.isfinite(expires)):
        return None
    if not clock_trusted:
        if bound == "at_least" or not any(
                tier["schedule"]["type"] == "never" for tier in tiers[:level]):
            return None
    elif now.timestamp() >= float(expires):
        return None
    return level, bound


def _level_decision(name, spec, readings, now, suns, clock_trusted, level,
                    tier):
    """What a load does while an operator holds it at a level.

    The steps of the level are the ones latched, each asked whether it lets
    the load run now. The floor is decided before this is reached and wins
    over it. `tier` stays the level the battery has put the load at, so the
    published shed level keeps saying what the battery decided and the page
    can say what the load goes back to.
    """
    ladder = spec["shed_ladder"]
    held = ladder["tiers"][:level]
    runs = all(_permits(tier, now, suns, clock_trusted) is not False
               for tier in held)
    return Decision(
        name, runs, tier, OVERRIDE,
        "forced to %s by an operator" % level_words.describe(held),
        _reading(readings, ladder["source"], ladder["stale_after"]))


def _strip_expanding(switches, names, tier):
    """The switches without the overrides on `names` that add load, and the
    names dropped. `tier` is the level the battery has put a ladder load at,
    which a level held exactly is compared against; None leaves those."""
    loads = switches.get("loads") or {}
    dropped = [name for name in names
               if guard.expands(loads.get(name), tier)]
    if not dropped:
        return switches, []
    return (dict(switches, loads={name: entry for name, entry in loads.items()
                                  if name not in dropped}), dropped)


_DROPPED = ("; an override that adds load was not applied while the "
            "battery is low or its charge is unknown")


_HELD = ("; an override that adds load holds the load as it was, since no "
         "charge reading is fresh")


#: What a dropped shedding switch is called among dropped overrides. A load
#: name cannot start with an underscore, so it never names a load.
SHEDDING_SWITCH = "_shedding"


def too_long(entry, now_epoch, longest, longest_shed=None):
    """Whether a stored override ends further off than it may.

    `longest` is the most one that can add load may last, in seconds, and
    `longest_shed` the most one that only reduces load may last. Without a
    separate figure for those, `longest` holds for both. A level held exactly
    is judged by the longer limit, since whether it adds load depends on
    where the battery has put the load.
    """
    expires = entry.get("expires_epoch") if isinstance(entry, dict) else None
    if longest_shed is not None and not guard.expands(entry):
        longest = longest_shed
    return (isinstance(entry, dict) and "force" in entry
            and isinstance(expires, (int, float))
            and not isinstance(expires, bool)
            and expires > now_epoch + longest + 60)


def _within_longest(switches, now, clock_trusted, longest,
                    longest_shed=None):
    """The switches without any override whose expiry is further off than
    it may be. Not applied while the clock is untrusted, when an expiry is
    not judged."""
    if longest is None or not clock_trusted:
        return switches
    loads = switches.get("loads") or {}
    kept = {name: entry for name, entry in loads.items()
            if not too_long(entry, now.timestamp(), longest, longest_shed)}
    return switches if len(kept) == len(loads) else dict(switches,
                                                         loads=kept)


def _binds(held, tier):
    """Whether a held level changes what the battery decided. A level held
    at least only matters while the battery has gone deeper than it, and at
    most only while the battery has not gone as deep."""
    level, bound = held
    return (bound == "exactly" or (bound == "at_least" and tier > level)
            or (bound == "at_most" and tier < level))


def _note_dropped(states, name, dropped):
    """Record the overrides dropped this pass, or none."""
    states[name] = dict(states.get(name) or {})
    states[name].pop("override_ignored", None)
    if dropped:
        states[name]["override_ignored"] = list(dropped)


def _apply_override(decision, name, switches, now, clock_trusted):
    """An operator's force, applied. Returns the decision and whether one is
    in force."""
    force = _override(name, switches, now, clock_trusted)
    if force is None:
        return decision, False
    return decision._replace(
        connected=(force == "on"), reason_code=OVERRIDE,
        reason="forced %s by an operator" % force), True


def _apply_switches(decision, name, switches, now, clock_trusted):
    """Let an operator's switches override a state-of-charge decision.

    Returns the decision and whether an operator instruction is in force for
    this load, which is what exempts it from the run and off timers.

    That second value is deliberately not read off the reason code. An
    instruction can be in force and still leave the reason code saying
    something else: with shedding switched off and the ladder already
    wanting the load on, the reason is whatever the ladder said, and keying
    the exemption on the code would let a timer hold the load down anyway.
    The operator would then watch their switch do nothing for the rest of
    the minimum off time.

    Never reached when the floor has fired. A floor an override can defeat is
    not a floor, and the number it defends is the one standing between a
    forgotten command and a damaged cell.
    """
    decision, forced = _apply_override(decision, name, switches, now,
                                       clock_trusted)
    if forced:
        return decision, True

    if not switches.get("shedding_enabled", True):
        if decision.reason_code == AUTO_OFF:
            # Auto off is the operator's own choice for this load, and only a
            # force on gets past it. Its relay keeps its minimum times.
            return decision, False
        if not decision.connected:
            return decision._replace(
                connected=True, reason_code=SHEDDING_DISABLED,
                reason="would shed (%s) but shedding is switched off"
                       % decision.reason), True
        return decision, True
    return decision, False


# -- the timers -------------------------------------------------------------

def _hold(decision, spec, mono_now, state, operator=False, urgent=False):
    """Apply the minimum run and minimum off times.

    A recorder should not be cycled repeatedly, so a change of mind inside
    those windows waits. The timers exist to stop the ladder cycling a
    recorder as a battery wavers around a threshold. Two things get past
    them, and they get past for different distances.

    The floor always does. A minimum run time holding a load up while a cell
    sits under its floor would defeat the one rule with nothing above it.

    An operator instruction gets past a timer that is holding a load down
    after the ladder shed it, because a person is standing at the machine.
    An override and the shedding switch are the controls somebody reaches
    for when the automation is wrong, and a control that does nothing for
    half an hour reads as a broken control: the next move is to pull the
    relay wire, which loses the fail-safe as well.

    It does not get past a timer holding a load down after the *floor* shed
    it, and that is the one place the two differ. A cell weak enough to sag
    under this load and recover without it crosses its floor bounds as fast
    as the load is reconnected, so the floor alone would cycle the recorder
    at the cell's own rate. The off timer is what bounds that, and the
    shedding switch is exactly the thing most likely to be left off for
    weeks, so an exemption there is unbounded cycling nobody is watching.
    The decision still says so, with the seconds remaining, rather than
    appearing to ignore the switch.

    `urgent` is a heater's hard stop or daily cap, which like the floor gets past both timers
    and is not a thing to keep a heater running for.
    """
    floor = decision.reason_code == FLOOR
    commanded = state.get("commanded")
    since = state.get("since")
    new_state = dict(state)

    held_down_by_the_floor = (commanded is False
                              and state.get("commanded_by_floor", False))
    untimed = floor or urgent or (operator and not held_down_by_the_floor)

    if untimed or commanded is None or not isinstance(since, (int, float)):
        new_state["commanded"] = decision.connected
        new_state["commanded_by_floor"] = floor
        if commanded is not decision.connected:
            new_state["since"] = mono_now
        return decision, new_state

    if decision.connected == commanded:
        return decision, new_state

    held = mono_now - float(since)
    wanted = spec["min_run"] if commanded else spec["min_off"]
    if held < wanted:
        return (decision._replace(
            connected=commanded, reason_code=HELD_BY_TIMER,
            reason="%s; held for another %.0fs by the minimum %s time"
                   % (decision.reason, wanted - held,
                      "run" if commanded else "off")),
                new_state)

    new_state["commanded"] = decision.connected
    new_state["commanded_by_floor"] = floor
    new_state["since"] = mono_now
    return decision, new_state


# -- the whole node ---------------------------------------------------------

#: Load types decided by a shed ladder.
LADDER_TYPES = ("dc_branch",)

#: Load types decided on one temperature between two bounds.
#:
FAN_TYPES = ("cpu_fan", "vent_fan")

#: Load types decided on several temperatures and the sun.
#:
#: A declared type in none of these lists is refused rather than ignored,
#: because a load nobody drives and nobody mentions is indistinguishable from
#: one that is working.
HEATING_TYPES = ("battery_heating",)

#: Load types of two relays switched in order.
SEQUENCED_TYPES = ("sequenced_ac",)


def _apply_push(decision, spec, level, now, suns, clock_trusted):
    """The push to top balance's limit, laid over a decision already made.

    `level` is the level the push holds the load to at most, or None for
    off. A load the decision runs is turned off when the push's level does
    not let it run at that moment, and is otherwise left exactly as it was.
    So on each pass the push can only take a load off, never put one on,
    whatever the battery, the operator's switches and the timers decided.

    Returns the decision and whether the push turned it off. A load the push
    turns off gets past its minimum run time, as a force off does.
    """
    if not decision.connected:
        return decision, False
    tiers = spec["shed_ladder"]["tiers"]
    if level is not None and all(
            _permits(tier, now, suns, clock_trusted) is not False
            for tier in tiers[:level]):
        return decision, False
    reason = ("kept off %s" % PUSH_BY if level is None else
              "limited to %s %s" % (level_words.describe(tiers[:level]),
                                    PUSH_BY))
    return decision._replace(connected=False, reason_code=OVERRIDE,
                             reason=reason), True


def decide(local_now, mono_now, clock_trusted, readings, switches,
           specs, state, suns, blocked=False, longest=None,
           longest_shed=None, charge_known=True, push=None):
    """Decide every load on a node. Returns (decisions, new state).

    Pure, and takes two clocks because they answer different questions.

    `local_now` is a timezone-aware datetime. The schedules compare against
    it, and an override's expiry comes from its own timestamp, so there is one
    source for both and no way to pass a pair that disagree.

    `suns` is a sequence of per-day event mappings covering the day before,
    the day itself and the day after, because a solar window can reach across
    midnight in either direction.

    `mono_now` drives every age and every timer, because the wall clock steps
    by hours the first time it synchronises after a restored time, and every
    dwell would expire together.

    `blocked` is the low-battery guard's answer: an override that adds load
    is dropped, and the load's state names each one dropped, so the loop can
    take it out of the switches file and it does not return when the battery
    does.

    `charge_known` false says the guard blocks because no charge reading is
    fresh, not because the charge is low. A gap in the readings is not a low
    battery, so a load that is running keeps an override that adds load as it
    was, and the gap alone does not cycle it. A load that is off stays where
    the rest of the decision puts it.

    `longest` is the longest an override that can add load may last, in
    seconds, and `longest_shed` the longest one that only reduces load may.
    One whose expiry is further off is not read, so a hand-edited file cannot
    hold a load for longer than the page and the command line allow.

    `push` is a running push to top balance, as balance.push_limits gives
    it, or None. Each load it limits is decided as it would be without it,
    and then turned off when the push's level does not let it run. The loads
    it names for auto off go off with the loads they follow, whose hours are
    then read with the push's limits. See monitoring/control/balance.py.
    """
    decisions = {}
    new_state = {}
    all_switches = _within_longest(switches, local_now, clock_trusted,
                                   longest, longest_shed)
    # A gap in the readings leaves the shedding switch as it was, for the
    # same reason a running load keeps its override: no reading is not a low
    # battery.
    # Only a switch that was in effect is left alone. If the guard was
    # already reading it as on, a gap does not turn it back off.
    was_read_as_on = any(
        SHEDDING_SWITCH in ((state.get(name) or {}).get("override_ignored")
                            or ())
        for name in specs)
    shedding_blocked = (blocked and (charge_known or was_read_as_on)
                        and not all_switches.get("shedding_enabled", True))
    if shedding_blocked:
        # Switching shedding off adds load, so it reads as on while blocked.
        all_switches = dict(all_switches, shedding_enabled=True)

    for name in sorted(specs):
        spec = specs[name]
        prior = state.get(name) or {}
        operator = urgent = False
        switches, dropped = all_switches, []
        was_running = prior.get("commanded") is True
        # An irrigation run stops on its own when its shunt reading is not
        # fresh, so it is not held through a gap.
        # Only an override that was in effect is held. One the guard was
        # already dropping was never applied, so a gap does not start it.
        holds = (blocked and not charge_known and was_running
                 and not prior.get("override_ignored")
                 and spec["type"] not in SEQUENCED_TYPES)
        if blocked:
            names = [name]
            if spec["type"] in SEQUENCED_TYPES:
                from monitoring.control import irrigation
                names.append(irrigation.inverter_name(name))
            if not holds:
                switches, dropped = _strip_expanding(all_switches, names, None)
            if shedding_blocked and spec["type"] in LADDER_TYPES:
                dropped = dropped + [SHEDDING_SWITCH]
        if spec["type"] in SEQUENCED_TYPES:
            from monitoring.control import irrigation
            second = irrigation.inverter_name(name)
            pump, inverter, load_state, inverter_state = (
                irrigation.irrigation_decision(
                    name, spec, readings, local_now, mono_now, suns,
                    clock_trusted, switches, prior, state.get(second) or {}))
            # The sequence times itself, so neither relay goes through the
            # minimum run and off times.
            decisions[name] = pump
            decisions[second] = inverter
            new_state[name] = load_state
            new_state[second] = inverter_state
            _note_dropped(new_state, name, dropped)
            continue

        if spec["type"] in LADDER_TYPES:
            decision, load_state = ladder_decision(
                name, spec, readings, local_now, mono_now, suns,
                clock_trusted, prior)
            if blocked and not holds:
                switches, more = _strip_expanding(switches, [name],
                                                  decision.tier)
                dropped = dropped + more
            # With shedding off a load the tiers shed runs, so auto off is
            # asked about it too.
            if (decision.reason_code != FLOOR
                    and (decision.connected
                         or not switches.get("shedding_enabled", True))
                    and spec.get("auto_off")
                    and ((switches.get("auto_off") or {}).get(name) is True
                         or (push is not None and name in push["auto_off"]))
                    and clock_trusted):
                follows = spec["auto_off"]["follows"]
                followed = {follow: new_state.get(follow)
                            or state.get(follow) for follow in follows}
                # The hours the loads it follows hold, the push's limits
                # among them.
                window = auto_off_window(
                    spec, specs, followed,
                    _followed_switches(switches, follows, followed, blocked,
                                       charge_known),
                    local_now, suns, push=push)
                if window is not None:
                    decision = decision._replace(
                        connected=False, reason_code=AUTO_OFF,
                        reason="kept off while %s are off, until %s" % (
                            " and ".join(spec["auto_off"]["follows"]),
                            "they come back" if window[1] is None else
                            local_now.fromtimestamp(
                                window[1], local_now.tzinfo).strftime(
                                    "%H:%M")))
            if decision.reason_code != FLOOR:
                held = _held_level(name, spec, switches, local_now,
                                   clock_trusted)
                # With shedding off the battery gives the load every hour, so
                # a bound is measured against that.
                given = (decision.tier
                         if switches.get("shedding_enabled", True) else 0)
                if held is not None and _binds(held, given):
                    pinned = _level_decision(
                        name, spec, readings, local_now, suns, clock_trusted,
                        held[0], decision.tier)
                    # A pin or a cap never brings back a load auto off holds
                    # off, so it adds no load the guard does not count. A
                    # minimum does, as a force on does.
                    if not (decision.reason_code == AUTO_OFF
                            and pinned.connected and held[1] != "at_least"):
                        decision, operator = pinned, True
                else:
                    decision, operator = _apply_switches(
                        decision, name, switches, local_now, clock_trusted)
                if (push is not None and name in push["limit"]
                        and not (clock_trusted and is_short(
                            (switches.get("loads") or {}).get(name),
                            local_now.timestamp()))):
                    decision, pushed = _apply_push(
                        decision, spec, push["limit"][name], local_now, suns,
                        clock_trusted)
                    operator = operator or pushed
        elif spec["type"] in FAN_TYPES:
            if spec["type"] == "vent_fan":
                decision, load_state = vent_fan_decision(
                    name, spec, readings, mono_now, prior)
            else:
                decision, load_state = fan_decision(name, spec, readings,
                                                    prior)
            # An override, and not the shedding switch. Shedding is about
            # the battery, and switching it off must not run a fan.
            decision, operator = _apply_override(
                decision, name, switches, local_now, clock_trusted)
        elif spec["type"] in HEATING_TYPES:
            decision, load_state = heating_decision(
                name, spec, readings, local_now, mono_now, suns, clock_trusted,
                prior)
            hard_stop = load_state.get("hard_stop", False)
            urgent = hard_stop or load_state.get("cap_stop", False)
            if not hard_stop:
                # An override, and not the shedding switch, as for a fan.
                decision, operator = _apply_override(
                    decision, name, switches, local_now, clock_trusted)
            elif _override(name, switches, local_now, clock_trusted) == "on":
                # A hard stop a person can defeat is not one, and the snap-disc
                # is not the only thing that should be left. They still get told
                # why their switch appears to do nothing.
                decision = decision._replace(
                    reason="%s; an operator's force on does not get past it"
                           % decision.reason)
        else:
            decision = Decision(
                name, False, 0, REFUSED,
                "load type %r is declared but this controller does not drive "
                "it" % spec["type"], None)
            load_state = dict(prior)

        load_state = dict(load_state)
        load_state.pop("override_ignored", None)
        if holds and _strip_expanding(switches, [name], decision.tier)[1]:
            decision = decision._replace(reason=decision.reason + _HELD)
        if dropped:
            decision = decision._replace(reason=decision.reason + _DROPPED)
            load_state["override_ignored"] = list(dropped)
            # A guard that sheds a load that is running gets past the minimum
            # run time, as the floor does: the timer must not hold up what
            # the guard is there to stop. A load already off is left to its
            # own timers, so a load the floor shed stays held down.
            urgent = urgent or (
                not decision.connected and was_running
                and bool(set(dropped) - set(prior.get("override_ignored")
                                            or ())))

        if (spec["type"] in FAN_TYPES + HEATING_TYPES
                and not load_state.get("informed")
                and not load_state.get("applied")):
            # Nothing reaches the pin before a reading informs a decision,
            # so a timer started here would time a drive that never went
            # out, and hold the first real decision against it. A pin that
            # has been driven is timed whatever the record of readings says.
            decisions[name] = decision
            new_state[name] = load_state
            continue

        decision, load_state = _hold(decision, spec, mono_now, load_state,
                                     operator, urgent)
        decisions[name] = decision
        new_state[name] = load_state

    return decisions, new_state


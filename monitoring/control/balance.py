"""When the monitored pack last reached top balance, whether another is due,
and the push that sheds load until it does.

A lithium pack's cells drift apart as it cycles. Its management system bleeds
the high cells only while the pack sits at the top of its charge, so the cells
come back together only on a charge that holds the pack there for a while.

Top balance
-----------
The cell test passes when the highest cell is at least `top_volts` and the
spread between the highest and the lowest cell is under `spread_below`. Top
balance is reached when the test has held for `hold`, without a break.

A fresh reading that fails the test starts the hold again. A pass with no
fresh reading neither counts toward the hold nor starts it again, but a gap
longer than `stale_after` since the last reading that passed does start it
again: nothing vouches for the cells across the gap. The hold is measured
between the readings themselves, by the moment each was taken, so one reading
seen on several passes counts once, and the hold completes on a reading, not
on time passing with none.

While the clock is not trusted nothing is timed and nothing is recorded. The
record is a wall time, and a hold timed across a clock nobody trusts would
record a time nobody can place.

When the hold completes, the time is recorded as the last top balance. A run
of passing readings records one balance however long it lasts. A balance is
due when the last one is more than BALANCE_INTERVAL_DAYS days ago, or none is
recorded.

The record goes to the card before the loop state that says the hold
completed. A hold that a restart finds completed counts as completed only
when the balance it recorded is the one on the card. Otherwise the record
was lost, so the hold starts again and the next one records it.

The push to top balance
-----------------------
An operator can start a push. While it runs, the loads its block names are
held back so that the pack charges to the top and stays there: each named
load is limited to a level of its ladder, or kept off, and the loads named
under auto_off go off with the loads they follow.

The push only reduces load. Each load it limits is decided as it would be
without the push: the floor, the tiers, the low-battery guard, the operator's
switches and the timers. The push's limit then applies to what came out. A
load the decision runs is turned off when the push's level does not let it
run on that pass, and every other decision is left exactly as it was. So
from any state, a pass with the push never runs a load that the same pass
without it keeps off. A load the push turns off gets past its minimum run
time, as a force off does. A load the push lets run waits out its minimum off
time as it would without the push. The loads named for auto off go off with
the loads they follow, whose hours are read with the push's limits.

That holds for each pass, not for a whole day. The timers carry the push's
effect from one pass to the next: a load the push let come on can be held on
for up to its minimum run time, and a load the push took off early can come
back up to its minimum off time sooner than it would have without the push.

While the clock is not trusted, a limit to a level whose hours need the clock
lets the load run, since those hours cannot be placed, and a limit to off
still holds, as a force off does. The end time is not judged either, so the
loop also counts how long the clock has been untrusted without a break in
its own process. Once that reaches the push's longest, the push ends and
holds nothing back, and no balance is recorded.

The push never writes the switches it is laid over. When it ends, the
switches apply again as they stand: an override still in force binds again,
one that reached its end during the push has gone, one set during the push
stands, and auto off is as its box says.

A push ends at the first of these: top balance is recorded at or after its
start, it reaches its end time, or an operator stops it. A push started while
a completed hold still stands ends on the next pass: the cells are at top
balance, so that time is recorded again. The same holds when the clock
stepped back between the start and the hold. Its start and its end
time are kept in the switches file on the card, and whether it runs is worked
out again on every pass from that and the last top balance, so a restart
cannot lose it or leave it half applied.

Nothing here reads a clock or a file. The loop passes the readings, the
monotonic time and the wall time.
"""

import math

from monitoring.control import levels

#: Days between top balances. A balance is due when the last one is more than
#: this many days ago. Set here rather than in a node file, so that
#: everything that asks whether a balance is due gets the same answer.
BALANCE_INTERVAL_DAYS = 15

#: The cell test and the hold, as a node file's balance block has them when it
#: does not say otherwise.
TOP_VOLTS = 3.50
SPREAD_BELOW = 0.010
HOLD_SECONDS = 2 * 3600.0

#: The longest gap between two passing readings inside one hold, by default.
#: The same limit the camera ladders give the pack's readings.
STALE_AFTER_SECONDS = 10 * 60.0

#: The longest a push to top balance runs, by default.
PUSH_SECONDS = 5 * 86400.0

#: What a push says it is, in the reason a load it holds publishes.
PUSH_BY = "by the push to top balance"

#: The states of a push.
NONE, RUNNING, EXPIRED, REACHED = "none", "running", "expired", "reached"

#: Every field the controller publishes about top balance and the push. Some
#: are absent on a pass that cannot give them: see Tracker.fields and
#: push_fields.
PUBLISHED_FIELDS = (
    "last_balance_time", "balance_days_since", "balance_due",
    "balance_target_met", "hold_remaining_s", "balance_hold_done",
    "balance_cell_max_volts", "balance_cell_spread_volts", "push_active",
    "push_ends_at", "push_hours_left",
)

_DAY = 86400.0


def _epoch(value):
    """A finite number of seconds, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def balance_due(last_balance_time, now):
    """Whether a top balance is due at `now`.

    Both are epoch seconds. Due when none is recorded, which is a
    `last_balance_time` of None or of anything that is not a finite number,
    and when the last one is more than BALANCE_INTERVAL_DAYS days before
    `now`. Exactly that many days is not yet due.
    """
    last = _epoch(last_balance_time)
    if last is None:
        return True
    return float(now) - last > BALANCE_INTERVAL_DAYS * _DAY


class Tracker:
    """One node's top balance hold.

    `spec` is the node file's balance block, as spec.load_balance returns it.
    `last_balance_time` is the last top balance on record, or None.
    """

    def __init__(self, spec, last_balance_time=None):
        self.spec = spec
        #: The last top balance, in epoch seconds, or None.
        self.last = _epoch(last_balance_time)
        #: Whether the hold completed on the last pass observed.
        self.reached = False
        #: Whether the last pass had a fresh reading that passes the test.
        self.met = False
        self.cell_max = None
        self.spread = None
        self._since = None
        self._seen = None
        self._stamp = None
        self._done = False

    def _restart(self):
        self._since = None
        self._seen = None
        self._done = False

    def lost(self):
        """Forget the hold, for a pass this tracker could not take."""
        self._restart()
        self._stamp = None
        self.reached = False
        self.met = False
        self.cell_max = None
        self.spread = None

    def snapshot(self):
        """What a restart of the loop within one boot keeps, for the state
        file. The stamps are on the monotonic clock. `last` is the top
        balance a completed hold recorded."""
        return {"since": self._since, "seen": self._seen,
                "stamp": self._stamp, "done": self._done, "last": self.last}

    def restore(self, held):
        """Take back what `snapshot` returned. A record that does not hold
        together is ignored, and the hold starts afresh.

        A completed hold comes back as completed only when the balance it
        recorded is the one on the card, which this tracker was made with.
        Otherwise that balance never reached the card, so the hold counts as
        not completed and starts again, and the next one records it.
        """
        if not isinstance(held, dict):
            return
        since, seen = _epoch(held.get("since")), _epoch(held.get("seen"))
        if (since is None) != (seen is None) or (
                since is not None and seen < since):
            return
        done = held.get("done") is True and since is not None
        if done and (self.last is None
                     or _epoch(held.get("last")) != self.last):
            return
        self._since, self._seen = since, seen
        self._stamp = _epoch(held.get("stamp"))
        self._done = done

    def _reading(self, readings):
        """The pack's reading: (usable, cell_max, spread, taken)."""
        spec = self.spec
        record = readings.get(spec["device"]) or {}
        fields = record.get("fields") or {}
        high = _epoch(fields.get(spec["cell_max"]["field"]))
        spread = _epoch(fields.get(spec["cell_spread"]["field"]))
        age = _epoch(record.get("age_seconds"))
        if high is None or spread is None or age is None or (
                age > spec["stale_after"]):
            return False, None, None, None
        return True, high, spread, (_epoch(record.get("taken_at")), age)

    def observe(self, mono, wall, readings):
        """Take one pass. `wall` is the epoch on a trusted clock, or None.

        Sets `reached` when the hold completed on this pass, and then
        `last` to `wall`.
        """
        spec = self.spec
        self.reached = False
        usable, high, spread, taken = self._reading(readings)
        self.cell_max, self.spread = high, spread
        self.met = usable and (high >= spec["top_volts"]
                               and spread < spec["spread_below"])
        if wall is None:
            self._restart()
            self._stamp = None
            return
        if usable:
            stamp, age = taken
            # A reader that carries no stamp still says how old the reading
            # is, which places it.
            moment = stamp if stamp is not None else mono - age
            if moment != self._stamp:
                self._stamp = moment
                if not self.met:
                    self._restart()
                else:
                    if (self._since is None
                            or moment - self._seen > spec["stale_after"]):
                        self._since = moment
                        self._done = False
                    self._seen = moment
                    if not self._done and (
                            moment - self._since >= spec["hold"]):
                        self._done = True
                        self.reached = True
                        self.last = float(wall)
        if self._seen is not None and mono - self._seen > spec["stale_after"]:
            self._restart()

    @property
    def holding(self):
        """Whether a hold is running and has not yet completed."""
        return self._since is not None and not self._done

    @property
    def standing(self):
        """Whether a hold has completed and nothing has broken it since: no
        failing reading, no gap, no pass on an untrusted clock."""
        return self._done

    def renew(self, wall):
        """Record `wall`, a trusted wall time, as the last top balance again,
        while a completed hold still stands. Returns whether it did."""
        if not self._done or _epoch(wall) is None:
            return False
        self.last = float(wall)
        return True

    def remaining(self):
        """Seconds the hold still needs, 0 when no hold is running or the
        running one has completed."""
        if not self.holding:
            return 0.0
        return max(0.0, self.spec["hold"] - (self._seen - self._since))

    def fields(self, wall):
        """The published fields. `wall` is the epoch on a trusted clock, or
        None.

        `last_balance_time` is absent while none is recorded. The days since
        it, and whether one is due, need the clock, so they are absent while
        it is not trusted, except that a balance is always due while none is
        recorded. The cells are absent without a fresh reading.

        `hold_remaining_s` is 0 both while no hold runs and once the running
        one has completed. `balance_hold_done` tells the two apart: 1 while a
        completed hold still stands.
        """
        out = {"balance_target_met": 1.0 if self.met else 0.0,
               "hold_remaining_s": float(self.remaining()),
               "balance_hold_done": 1.0 if self._done else 0.0}
        if self.cell_max is not None:
            out["balance_cell_max_volts"] = float(self.cell_max)
            out["balance_cell_spread_volts"] = float(self.spread)
        if self.last is None:
            out["balance_due"] = 1.0
            return out
        out["last_balance_time"] = float(self.last)
        if wall is not None:
            out["balance_days_since"] = max(0.0, (wall - self.last) / _DAY)
            out["balance_due"] = 1.0 if balance_due(self.last, wall) else 0.0
        return out


# -- the push -----------------------------------------------------------------

def push_entry(value):
    """A stored push as the switches file holds it, or None when there is
    none or it does not hold together: a start and an end, both finite, the
    end after the start."""
    if not isinstance(value, dict):
        return None
    started = _epoch(value.get("started_epoch"))
    expires = _epoch(value.get("expires_epoch"))
    if started is None or expires is None or expires <= started:
        return None
    return {"started_epoch": started, "expires_epoch": expires}


def push_status(entry, last_balance_time, now, trusted, longest,
                untrusted_for=None):
    """Where a stored push stands: (state, end).

    `state` is NONE with nothing stored, REACHED once top balance is recorded
    at or after its start, EXPIRED once a trusted clock reaches its end, and
    RUNNING otherwise. `end` is its end time, which is never more than
    `longest` after its start, however the file was edited.

    While the clock is not trusted the end cannot be placed, so the end time
    does not expire a push. `untrusted_for` is how long the clock has been
    untrusted without a break, in seconds on the monotonic clock, or None.
    Once that reaches `longest`, the push has run at least that long, and it
    is EXPIRED.
    """
    entry = push_entry(entry)
    if entry is None:
        return NONE, None
    started = entry["started_epoch"]
    end = min(entry["expires_epoch"], started + float(longest))
    last = _epoch(last_balance_time)
    if last is not None and last >= started:
        return REACHED, end
    if trusted and now >= end:
        return EXPIRED, end
    if (not trusted and untrusted_for is not None
            and untrusted_for >= float(longest)):
        return EXPIRED, end
    return RUNNING, end


def push_fields(state, end, now, trusted):
    """The published fields of a push. The end and the hours left are
    absent while none runs, and the hours left also while the clock is not
    trusted."""
    out = {"push_active": 1.0 if state == RUNNING else 0.0}
    if state == RUNNING:
        out["push_ends_at"] = float(end)
        if trusted:
            out["push_hours_left"] = max(0.0, (end - now) / 3600.0)
    return out


def push_limits(push, end):
    """What a running push holds, for the decision: the level each named load
    is limited to, None for off, the loads it turns auto off on for, and the
    end."""
    return {"limit": {name: limit["level"]
                      for name, limit in push["limit"].items()},
            "auto_off": list(push["auto_off"]), "ends_epoch": float(end)}


def _live(entry, now, clock_trusted):
    """Whether a stored override reads as in force: a readable end not yet
    passed. While the clock is not trusted the end is not judged, and the
    decision applies its own rules for that."""
    expires = _epoch(entry.get("expires_epoch"))
    if expires is None:
        return False
    return not clock_trusted or now.timestamp() < expires


def _no_more(entry, limit, tiers, now, clock_trusted):
    """Whether an operator's override in force already holds a load at the
    push's limit or below it, so the push leaves it as it is: a force off, or
    a cap or a level held exactly at the limit's level or deeper. A minimum,
    a force on, a level held shallower, and an override that has ended do
    not, and the push's limit takes their place while it runs. Either way
    the load runs no more than the override alone would run it."""
    if not isinstance(entry, dict) or not _live(entry, now, clock_trusted):
        return False
    force = entry.get("force")
    if force == "off":
        return True
    if limit is None or force != "level":
        return False
    level = entry.get("level")
    return (levels.valid(level, tiers)
            and entry.get("bound", "exactly") in ("exactly", "at_most")
            and level >= limit)


def _raised(entry, depth, tiers, now, clock_trusted):
    """The level an operator's override in force holds a load at, whatever
    the battery does, or None: 0 for a force on, the level for a level held
    exactly, and the level for a minimum while the battery's level `depth`
    is deeper than it."""
    if not isinstance(entry, dict) or not _live(entry, now, clock_trusted):
        return None
    force = entry.get("force")
    if force == "on":
        return 0
    if force != "level" or not levels.valid(entry.get("level"), tiers):
        return None
    level, bound = entry["level"], entry.get("bound", "exactly")
    if bound == "exactly" or (bound == "at_least" and depth > level):
        return level
    return None


def merge(switches, push, specs, now, clock_trusted, depths=None):
    """The switches with a running push laid over them, as the hours of the
    loads it limits are read when another load follows them.

    `depths` gives each load's level as the battery has put it, 0 for one
    not given. Each load the push limits is held to what runs it with the
    push: the operator's own override when it already holds the load at the
    limit or below; the deeper of the two levels, held exactly, when the
    override raises the load above the battery's level; and otherwise the
    push's limit, as a cap at a level, or a force off. Each ends when the
    push does. Auto off is on for the loads the push names. The switches
    given are not changed.

    The decision itself does not read these: it decides each load as it
    would without the push and then applies the push's limit to what came
    out. See decide._apply_push.
    """
    loads = dict(switches.get("loads") or {})
    for name, level in push["limit"].items():
        spec = specs.get(name)
        if spec is None or "shed_ladder" not in spec:
            continue
        tiers = spec["shed_ladder"]["tiers"]
        held = loads.get(name)
        if _no_more(held, level, tiers, now, clock_trusted):
            continue
        entry = {"expires_epoch": push["ends_epoch"]}
        raised = _raised(held, (depths or {}).get(name, 0), tiers, now,
                         clock_trusted)
        if level is None:
            entry["force"] = "off"
        elif raised is not None:
            entry.update(force="level", level=max(raised, int(level)),
                         bound="exactly")
        else:
            entry.update(force="level", level=int(level), bound="at_most")
        loads[name] = entry
    auto_off = dict(switches.get("auto_off") or {})
    for name in push["auto_off"]:
        if name in specs:
            auto_off[name] = True
    return dict(switches, loads=loads, auto_off=auto_off)


def cuts(limit, entry):
    """Whether a push's limit, a level or None for off, runs a load less
    than an operator's override asks for: a force on, or a minimum or a pin
    at a level that runs the load more than the limit's. A force off, a cap,
    and a level at the limit or deeper are not cut."""
    if not isinstance(entry, dict):
        return False
    force = entry.get("force")
    if force == "on":
        return True
    if force != "level" or entry.get("bound", "exactly") == "at_most":
        return False
    level = entry.get("level")
    return limit is None or (isinstance(level, int)
                             and not isinstance(level, bool)
                             and level < limit)


def limit_words(push, name):
    """What a push's limit holds one load to, in words."""
    words = push["limit"][name]["words"]
    return ("off" if words == "Off"
            else "limited to " + words[:1].lower() + words[1:])


def describe(push):
    """What a push does, in words, one phrase per load."""
    out = ["%s %s" % (name, limit_words(push, name))
           for name in sorted(push["limit"])]
    out.extend("%s on auto off" % name for name in push["auto_off"])
    return out

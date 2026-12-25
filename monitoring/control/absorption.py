"""How long the charger holds absorption: the absorption time manager.

The charger holds its absorption voltage for up to its absorption time limit
and then drops to float. A lithium pack that is not full, or one that is due
a top balance, wants a long hold: the cells reach the top, and the balancing
circuit has time to work there. A full pack with no balance due wants a short
one, because hours at absorption voltage do a full pack no good.

This module decides the target and leaves a request for the charger's
collector, which owns the serial port and enforces limits of its own. It
reads no device and keeps no state. The controller passes in what it knows
and keeps what comes back, in a small state file that read_state and
write_state read and write.

One pass
--------
step() is what the controller does on each pass. It does nothing while
the manager is off, while the clock is not trusted, while the charger
reports a battery type other than user defined, and while there is no
fresh state of charge or no top balance reading. Otherwise it calls
decide(). A request is left when the target changes. It is also left
when the charger reads a time other than the target and no request for
the target younger than RESEND_SECONDS stands, so a request the collector
skipped, failed or never saw is asked again, at most once an hour.

The rule
--------
Long when the pack reads under the short threshold or a top balance is due.
Short only when the pack reads at or over the short threshold and no top
balance is due. A target already set has a band: it goes long only under
the long threshold, and short only at the short threshold or over. Inside
the band it stays as it is, so a state of charge that hovers at one figure
does not flip it. The target changes at most once in `min_change_seconds`.
With no reading of the state of charge or of the balance, nothing changes:
the manager never guesses.

The off switch
--------------
Off means no request stands. Turning the manager off writes the switch
first and then removes the request file, and it removes the request even
when the switch cannot be written. A controller pass leaves a request with
write_request_unless_off, which reads the switch before the request is
written and again after. When the switch reads off, it removes any request
there. Either the pass reads the switch after it went off and removes its
own request, or its request was written before the switch went off and the
removal that follows takes it away. So once off is written and any pass in
progress has ended, no request stands. A removal that fails is made good by
the next pass, which finds the switch off. A Set the collector sent before
then stays on the charger: off leaves the charger at the last time written.

The request ids
---------------
The collector handles each id once, and only an id above the last one it
handled. next_request_id gives the id to start from, read from the request
file and the collector's record, so a controller that starts again does not
reuse an id. It is read when the controller starts, and the ids count up
from there.
"""

import collections
import json
import math
import os

from ..drivers import vedirect
from . import files

LONG, SHORT = "long", "short"

#: What a node file can set, and the values used where it sets nothing.
DEFAULTS = {
    "long_hours": 8.0,
    "short_hours": 2.0,
    "long_below_pct": 95.0,
    "short_at_pct": 98.0,
    "min_change_seconds": 6 * 3600.0,
}

#: What decide() returns. `target` is LONG, SHORT or None for no target.
#: `hours` is the target's absorption time. `change` is whether to leave a
#: request: the target differs from the one before and may change.
Decision = collections.namedtuple("Decision",
                                  ("target", "hours", "change", "reason"))

#: Where the files are when the node file does not say: the request the
#: charger's collector reads, the off switch, and the target the controller
#: keeps across a restart. All on the card, beside the other files that
#: outlive a reboot.
REQUEST_FILE = os.path.join(files.PERSIST_DIR, "absorption-request.json")
SWITCH_FILE = os.path.join(files.PERSIST_DIR, "absorption-switch.json")
STATE_FILE = os.path.join(files.PERSIST_DIR, "absorption-state.json")

#: How long a request for the target is given before another is left, while
#: the charger still reads another time. The collector carries out no
#: request older than this, so by then the one before can no longer be
#: carried out.
RESEND_SECONDS = vedirect.MAX_REQUEST_AGE_SECONDS

#: While the collector reports the requests for the target failed, the wait
#: doubles with each one in a row, up to this. A charger that refuses every
#: write is then asked a few times a day, not every hour.
MAX_RESEND_SECONDS = 24 * 3600.0

#: The most failed requests in a row that are counted. The wait reaches
#: MAX_RESEND_SECONDS well before.
MAX_BACKOFF = 16

#: The oldest a reading of the charger may be and still count. Its collector
#: publishes one every 30 seconds.
CHARGER_STALE_SECONDS = 600.0

#: Every field the controller publishes about the manager. Some are absent
#: on a pass that cannot give them: see fields_for().
PUBLISHED_FIELDS = (
    "absorption_enabled", "absorption_target_hours",
    "absorption_charger_hours", "absorption_in_sync",
    "absorption_last_result", "absorption_reason",
    "absorption_last_request_age_s",
)

#: The words absorption_reason gives. Short, for a dashboard table.
REASON_DISABLED = "disabled"
REASON_UNTRUSTED = "clock untrusted"
REASON_PRESET = "not user-defined: battery type %g"
REASON_NO_CHARGE = "no reading: state of charge"
REASON_NO_BALANCE = "no reading: top balance"
REASON_LONG_BALANCE = "long: top balance due"
REASON_LONG_PUSH = "long: a push to top balance runs"
REASON_LONG_CHARGE = "long: charge below %g%%"
REASON_SHORT = "short: charge %g%% or more, no top balance due"
REASON_SHORT_BAND = "short: charge from %g%% to %g%%, no top balance due"
REASON_HOLD = "hold: wants %s, one change in %g h at most"
REASON_FAILED = "failed, see the controller log"

#: What the charger reads, from its collector: the absorption time in
#: hours, the battery type, and the id and result of the last request it
#: handled. Each is None when it is not known.
Charger = collections.namedtuple(
    "Charger", ("hours", "battery_type", "write_id", "result"))
NO_CHARGER = Charger(None, None, None, None)

#: The request that stands in the request file: its id, its time in
#: hundredths of an hour, and its age in seconds on this boot's monotonic
#: clock, None when that cannot be told.
Standing = collections.namedtuple("Standing", ("id", "hundredths", "age"))

#: What step() returns. `target` and `hours` are as decide() gives them,
#: `change` is whether the target changed, `write` is whether to leave a
#: request for `hours`, and `reason` is the words for absorption_reason.
Step = collections.namedtuple(
    "Step", ("target", "hours", "change", "write", "reason"))


def _number(value):
    """A finite number as a float, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def resolve_settings(settings=None):
    """The settings with the defaults filled in. Raises ValueError for a
    key that is not known or a value the charger's collector would refuse."""
    settings = dict(settings or {})
    unknown = set(settings) - set(DEFAULTS)
    if unknown:
        raise ValueError("unknown absorption settings: %s"
                         % ", ".join(sorted(map(str, unknown))))
    out = dict(DEFAULTS)
    for key, value in settings.items():
        number = _number(value)
        if number is None:
            raise ValueError("%s must be a number, found %r" % (key, value))
        out[key] = number
    for key in ("long_hours", "short_hours"):
        if not (vedirect.MIN_ABSORPTION_HOURS <= out[key]
                <= vedirect.MAX_ABSORPTION_HOURS):
            raise ValueError("%s must be from %g to %g hours, found %g" % (
                key, vedirect.MIN_ABSORPTION_HOURS,
                vedirect.MAX_ABSORPTION_HOURS, out[key]))
    if out["short_hours"] > out["long_hours"]:
        raise ValueError("short_hours must not be more than long_hours")
    if not 0.0 <= out["long_below_pct"] <= out["short_at_pct"] <= 100.0:
        raise ValueError("long_below_pct and short_at_pct must be percents, "
                         "with long_below_pct the lower")
    if out["min_change_seconds"] < 0:
        raise ValueError("min_change_seconds must not be negative")
    return out


def _hours(target, spec):
    if target == LONG:
        return spec["long_hours"]
    if target == SHORT:
        return spec["short_hours"]
    return None


def _wanted(soc, balance_due, previous, spec):
    """The target the readings ask for, and why."""
    if balance_due:
        return LONG, "a top balance is due"
    if soc < spec["long_below_pct"]:
        return LONG, "the pack reads %g%%, under %g%%" % (
            soc, spec["long_below_pct"])
    if soc >= spec["short_at_pct"]:
        return SHORT, ("the pack reads %g%%, at or over %g%%, and no top "
                       "balance is due" % (soc, spec["short_at_pct"]))
    if previous is None:
        return LONG, "the pack reads %g%%, under %g%%" % (
            soc, spec["short_at_pct"])
    return previous, ("the pack reads %g%%, between %g%% and %g%%, so the "
                      "target stays %s" % (soc, spec["long_below_pct"],
                                           spec["short_at_pct"], previous))


def decide(soc_pct, balance_due, now, last_change_time, settings=None,
           previous=None):
    """The absorption target for this pass.

    `soc_pct` is the pack's state of charge and `balance_due` whether a top
    balance is due, each None when there is no reading. `previous` is the
    target this returned last time, LONG, SHORT or None for none; anything
    else counts as none.

    `now` and `last_change_time` are seconds on one clock, and
    `last_change_time` is when the target last changed, or None when no
    change is known. A change less than `min_change_seconds` after the last
    one is held. A clock that reads earlier than the last change holds the
    target too, until it passes the hold. So a caller that keeps the stamp
    on a clock that starts again at each boot must drop it when the machine
    boots again. A `now` or a stamp that is not a finite number changes
    nothing.
    """
    spec = resolve_settings(settings)
    if previous not in (LONG, SHORT):
        previous = None
    hours = _hours(previous, spec)
    if _number(now) is None or (last_change_time is not None
                                and _number(last_change_time) is None):
        return Decision(previous, hours, False,
                        "the clock cannot be read, so no change")
    soc = _number(soc_pct)
    if soc is None or not 0.0 <= soc <= 100.0:
        return Decision(previous, hours, False,
                        "no state of charge reading, so no change")
    if not isinstance(balance_due, bool):
        return Decision(previous, hours, False,
                        "no top balance reading, so no change")
    wanted, why = _wanted(soc, balance_due, previous, spec)
    if wanted == previous:
        return Decision(previous, hours, False, why)
    if last_change_time is not None:
        elapsed = now - last_change_time
        if elapsed < spec["min_change_seconds"]:
            return Decision(previous, hours, False, (
                "%s, but the target changed %.1f h ago and changes at most "
                "once in %g h" % (why, max(elapsed, 0.0) / 3600.0,
                                  spec["min_change_seconds"] / 3600.0)))
    return Decision(wanted, _hours(wanted, spec), True, why)


# -- one pass ---------------------------------------------------------------

def _hundredths(hours):
    return int(round(hours * 100))


def in_sync(charger_hours, target_hours):
    """Whether the charger holds the target's time: within 0.02 h of it,
    the least change the collector writes. False when either is not
    known."""
    charger, target = _number(charger_hours), _number(target_hours)
    if charger is None or target is None:
        return False
    return (abs(_hundredths(charger) - _hundredths(target))
            < vedirect.MIN_ABSORPTION_CHANGE)


def _waiting_for(standing, hours, wait=RESEND_SECONDS):
    """Whether a request for `hours`, younger than `wait`, stands."""
    return (standing is not None and standing.age is not None
            and standing.hundredths == _hundredths(hours)
            and 0.0 <= standing.age < wait)


def failed_request(charger, standing):
    """Whether the collector reports the request that stands failed."""
    return (standing is not None and charger.write_id is not None
            and charger.write_id == standing.id
            and charger.result == vedirect.WRITE_FAILED)


def resend_wait(backoff, failed):
    """How long the request that stands is given before another is left.

    RESEND_SECONDS when the request was not reported failed: a skipped
    request, or one not handled yet, is asked again after an hour. When it
    failed, `backoff` is how many requests in a row failed before it, and
    the wait doubles for each failed request, that one included, up to
    MAX_RESEND_SECONDS.
    """
    if not failed:
        return RESEND_SECONDS
    count = min(max(int(backoff or 0), 0), MAX_BACKOFF) + 1
    return min(RESEND_SECONDS * 2.0 ** count, MAX_RESEND_SECONDS)


def _why(target, soc, balance_due, spec, pushing=False):
    if target == LONG:
        if pushing:
            return REASON_LONG_PUSH
        if balance_due:
            return REASON_LONG_BALANCE
        return REASON_LONG_CHARGE % spec["short_at_pct"]
    if soc >= spec["short_at_pct"]:
        return REASON_SHORT % spec["short_at_pct"]
    return REASON_SHORT_BAND % (spec["long_below_pct"], spec["short_at_pct"])


def kept(previous, reason, settings=None):
    """A Step that keeps `previous`, changes nothing and writes nothing."""
    spec = resolve_settings(settings)
    if previous not in (LONG, SHORT):
        previous = None
    return Step(previous, _hours(previous, spec), False, False, reason)


def step(soc_pct, balance_due, now, last_change_time, previous=None,
         settings=None, enabled=True, trusted=True, charger=NO_CHARGER,
         standing=None, pushing=False, wait=RESEND_SECONDS):
    """What one controller pass does. Returns a Step.

    `soc_pct`, `balance_due`, `now`, `last_change_time`, `previous` and
    `settings` are as decide() takes them. `enabled` is the off switch,
    `trusted` whether the wall clock is trusted, `charger` what the
    charger reads, and `standing` the request in the request file, or None.
    `pushing` is whether a push to top balance runs: it counts as a top
    balance due. `wait` is how long the request that stands is given, from
    resend_wait().

    Nothing changes and nothing is written while the manager is off, the
    clock is not trusted, the charger reads a battery type other than user
    defined, or there is no reading of the state of charge or of the top
    balance. Otherwise decide() gives the target. A request is written when
    the target changes, unless there was no target before and the charger
    already holds the time: then the target is kept and its hold starts
    with no request. A request is also written when the charger reads
    another time with no request for the target younger than `wait`
    standing.
    """
    spec = resolve_settings(settings)
    if previous not in (LONG, SHORT):
        previous = None

    def idle(reason):
        return kept(previous, reason, spec)

    if not enabled:
        return idle(REASON_DISABLED)
    if not trusted or _number(now) is None:
        return idle(REASON_UNTRUSTED)
    if (charger.battery_type is not None
            and charger.battery_type != vedirect.USER_DEFINED_BATTERY):
        return idle(REASON_PRESET % charger.battery_type)
    soc = _number(soc_pct)
    if soc is None or not 0.0 <= soc <= 100.0:
        return idle(REASON_NO_CHARGE)
    if pushing:
        balance_due = True
    if not isinstance(balance_due, bool):
        return idle(REASON_NO_BALANCE)
    decision = decide(soc, balance_due, now, last_change_time, spec, previous)
    if decision.change:
        held = previous is None and in_sync(charger.hours, decision.hours)
        return Step(decision.target, decision.hours, True, not held,
                    _why(decision.target, soc, balance_due, spec, pushing))
    free = decide(soc, balance_due, now, None, spec, previous)
    if free.change:
        reason = REASON_HOLD % (free.target,
                                spec["min_change_seconds"] / 3600.0)
    else:
        reason = _why(decision.target, soc, balance_due, spec, pushing)
    write = (decision.target is not None and charger.hours is not None
             and not in_sync(charger.hours, decision.hours)
             and not _waiting_for(standing, decision.hours, wait))
    return Step(decision.target, decision.hours, False, write, reason)


def fields_for(step_taken, enabled, charger, standing):
    """The fields to publish for a pass. The target, the charger's time,
    the last result and the age of the request are left out when not
    known. In sync is 1 only when both times are known and agree."""
    out = {"absorption_enabled": 1.0 if enabled else 0.0,
           "absorption_reason": step_taken.reason,
           "absorption_in_sync": 1.0 if in_sync(charger.hours,
                                                step_taken.hours) else 0.0}
    if step_taken.hours is not None:
        out["absorption_target_hours"] = float(step_taken.hours)
    if charger.hours is not None:
        out["absorption_charger_hours"] = float(charger.hours)
    if charger.result is not None:
        out["absorption_last_result"] = float(charger.result)
    if standing is not None and standing.age is not None:
        out["absorption_last_request_age_s"] = float(max(standing.age, 0.0))
    return out


# -- what the controller reads ----------------------------------------------

def _whole(value):
    """A request id as the collector takes one, or None."""
    number = _number(value)
    if (number is None or not number.is_integer()
            or not 0 <= number <= vedirect.MAX_REQUEST_ID):
        return None
    return int(number)


def charger_reading(readings, device):
    """What the charger reads, from the readings the controller has, or
    NO_CHARGER when its reading is older than CHARGER_STALE_SECONDS or
    there is none."""
    record = readings.get(device) or {}
    age = _number(record.get("age_seconds"))
    if age is None or age > CHARGER_STALE_SECONDS:
        return NO_CHARGER
    values = record.get("fields") or {}
    return Charger(_number(values.get("cfg_absorption_time_h")),
                   _number(values.get("cfg_battery_type")),
                   _whole(values.get("cfg_write_id")),
                   _number(values.get("cfg_write_result")))


def soc_reading(readings, source, stale_after):
    """The state of charge from `source`, {"device", "field"}, when its
    reading is no older than `stale_after` and reads from 0 to 100. None
    otherwise."""
    record = readings.get(source["device"]) or {}
    age = _number(record.get("age_seconds"))
    value = _number((record.get("fields") or {}).get(source["field"]))
    if age is None or age > stale_after or value is None:
        return None
    return value if 0.0 <= value <= 100.0 else None


def standing_request(path, this_boot, now):
    """The request in the request file, as a Standing, or None when there
    is none or it is not a request the collector would take. Its age is
    told only for a request written in this boot, on the monotonic clock
    `now`, and not when it is stamped later than `now`."""
    content = files.read_json(path)
    parsed = vedirect.parse_request(content)
    if parsed is None or parsed[0] is None or parsed[2] is not None:
        return None
    age = vedirect.request_age(content, this_boot, now)
    if age is not None and age < 0:
        age = None
    return Standing(parsed[0], parsed[1], age)


def highest_id(request_file, record_file):
    """The highest request id the request file and the collector's record
    name, or None.

    The record is read with the collector's own reader. One that is damaged
    names no id here. The collector then takes the request there as
    handled, and that id is the request file's.
    """
    found = []
    parsed = vedirect.parse_request(files.read_json(request_file))
    if parsed is not None and parsed[0] is not None:
        found.append(parsed[0])
    try:
        handled, outcome = vedirect.read_record(record_file)
    except vedirect.RecordDamaged:
        handled, outcome = None, None
    if handled is not None:
        found.append(handled)
    if outcome is not None and outcome[0] != vedirect.NO_REQUEST_ID:
        found.append(outcome[0])
    return max(found) if found else None


def id_after(*known):
    """The id for the next request: one above the highest of `known`,
    leaving out None, and 1 when none is known."""
    ids = [value for value in known if value is not None]
    return max(ids) + 1 if ids else 1


# -- the state the controller keeps -----------------------------------------

def read_state(path, this_boot):
    """The target the controller keeps, as {"target", "changed",
    "last_id", "backoff"}.

    `target` is LONG, SHORT or None. `changed` is when the target last
    changed, on the monotonic clock, and None unless the file was written
    in `this_boot`: that clock starts again at each boot. `last_id` is the
    last request id written, or None. `backoff` is how many requests in a
    row for the target the collector reported failed before the last one,
    from 0 to MAX_BACKOFF. A missing or damaged file, or a value that does
    not hold together, reads as none, and a backoff as 0.
    """
    record = files.read_json(path) or {}
    target = record.get("target")
    changed = _number(record.get("changed_monotonic"))
    if this_boot is None or record.get("boot_id") != this_boot:
        changed = None
    backoff = _whole(record.get("backoff"))
    return {"target": target if target in (LONG, SHORT) else None,
            "changed": changed, "last_id": _whole(record.get("last_id")),
            "backoff": min(backoff or 0, MAX_BACKOFF)}


def write_state(path, state, boot):
    """Keep the target on the card, with the boot its stamp belongs to.
    Mode 0644 and synced, as the other files kept across a reboot."""
    files.write_json(path, {"target": state["target"],
                            "changed_monotonic": state["changed"],
                            "last_id": state["last_id"],
                            "backoff": state.get("backoff", 0),
                            "boot_id": boot},
                     mode=0o644, durable=True)


#: A monotonic stamp is seconds since this boot. One above this, about 126
#: years, is a wall clock time given by mistake.
MAX_MONOTONIC_STAMP = 4e9

#: How far past the monotonic clock a stamp may read, for the time between
#: the caller reading the clock and the check here.
MONOTONIC_SLACK_SECONDS = 5.0


def write_request(path, hours, next_id, now=None, boot=None):
    """Leave a request for the charger's collector to set the absorption
    time.

    The request carries this boot's id and the monotonic clock, the way
    files.publish_reading stamps a reading. The collector carries a request
    out only in the boot that wrote it and within an hour of it, on that
    clock, so a step of the wall clock does not change its age. `now` and
    `boot` stand in for the clock and the boot id. A `now` given must be a
    stamp of CLOCK_MONOTONIC, the clock files.monotonic reads and the
    collector compares with. A stamp that is negative, over
    MAX_MONOTONIC_STAMP, or later than that clock reads by more than
    MONOTONIC_SLACK_SECONDS is a wall clock time or no time at all.

    Written by temp and rename, so the collector reads the whole of one
    request or the whole of the next. Mode 0644, so the collector can read
    it. Synced, because the file is kept on the card. The collector handles
    each id once, and only an id above the last one it handled, so
    `next_id` must rise with every request. Raises ValueError, and writes
    nothing, for an id, a time or a stamp the collector would not take, or
    where the kernel gives no boot id. Raises OSError when the file cannot
    be written, as on a full card.
    """
    if (isinstance(next_id, bool) or not isinstance(next_id, int)
            or not 0 <= next_id <= vedirect.MAX_REQUEST_ID):
        raise ValueError("a request id is a whole number from 0 to %d, "
                         "found %r" % (vedirect.MAX_REQUEST_ID, next_id))
    number = _number(hours)
    if number is None or not (vedirect.MIN_ABSORPTION_HOURS <= number
                              <= vedirect.MAX_ABSORPTION_HOURS):
        raise ValueError("an absorption time is from %g to %g hours, found %r"
                         % (vedirect.MIN_ABSORPTION_HOURS,
                            vedirect.MAX_ABSORPTION_HOURS, hours))
    boot = files.boot_id() if boot is None else boot
    if not isinstance(boot, str) or not boot:
        raise ValueError("the kernel gives no boot id, and the collector "
                         "takes no request without one")
    stamp = _number(files.monotonic() if now is None else now)
    if stamp is None:
        raise ValueError("the monotonic clock cannot be read")
    if (stamp < 0 or stamp > MAX_MONOTONIC_STAMP
            or stamp > files.monotonic() + MONOTONIC_SLACK_SECONDS):
        raise ValueError("%r is not a stamp of the monotonic clock, which "
                         "reads %r" % (now, files.monotonic()))
    files.write_json(path, {"id": next_id, "absorption_time_hours": number,
                            "boot_id": boot, "monotonic": stamp},
                     mode=0o644, durable=True)


def write_request_unless_off(path, hours, next_id, switch_path, now=None,
                             boot=None):
    """Leave a request unless the manager is off, and say whether one
    stands.

    The switch is read before the request is written and again after it.
    When it reads off, any request there is removed, so a request never
    outlives the off switch. See "The off switch" above.

    Each call writes the card and uses up an id, so call it only when the
    target changes or a request is due to be sent again, never on every
    pass. `now` and `boot` are as for write_request.

    Raises ValueError, and writes nothing, when `path` and `switch_path`
    name the same file, and as write_request does. Raises OSError when a
    file cannot be written or removed, as on a full card. The caller must
    handle it: the request may or may not stand, and the next call settles
    it.
    """
    if _same_file(path, switch_path):
        raise ValueError("the request file and the switch file are both %s"
                         % path)
    if not read_enabled(switch_path):
        _remove(path)
        return False
    try:
        write_request(path, hours, next_id, now=now, boot=boot)
    finally:
        # Also when the write raises: it may have failed after the rename,
        # with the request on the card.
        off = not read_enabled(switch_path)
        if off:
            _remove(path)
    return not off


def clear_request_if_off(request_path, switch_path):
    """Remove the request file while the manager is off, and say whether
    it is off.

    Off removes the request when the switch is written. A removal that
    failed then leaves a request on the card that the collector would still
    carry out, and with the manager off nothing writes another. So the
    controller calls this on each pass that reads the switch off, whatever
    else the pass can judge. A missing request file is not an error. Raises
    OSError when the file is there and cannot be removed: the next call
    tries again.
    """
    if read_enabled(switch_path):
        return False
    _remove(request_path)
    return True


def next_request_id(request_path, record_path):
    """The id to start from: one above the highest id in the request file
    and the collector's record, or 0 where neither holds one.

    The way to seed the ids when the controller starts. Both files are read
    tolerantly: a missing, damaged or partly readable file gives what ids it
    can, and nothing else. Raises ValueError when no id is left above
    vedirect.MAX_REQUEST_ID. Removing both files then starts the ids again
    from 0.
    """
    request = files.read_json(request_path) or {}
    record = files.read_json(record_path) or {}
    found = [value for value in (request.get("id"), record.get("handled"),
                                 record.get("id"))
             if not isinstance(value, bool) and isinstance(value, int)
             and 0 <= value <= vedirect.MAX_REQUEST_ID]
    following = max(found) + 1 if found else 0
    if following > vedirect.MAX_REQUEST_ID:
        raise ValueError("no request id is left above %d; remove %s and %s "
                         "to start the ids again from 0"
                         % (vedirect.MAX_REQUEST_ID, request_path,
                            record_path))
    return following


def _same_file(first, second):
    """Whether two paths name one file, however they are spelled."""
    if os.path.realpath(first) == os.path.realpath(second):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def read_enabled(path):
    """Whether the manager may leave requests.

    A missing file reads as enabled, which is the state of a machine nobody
    has touched. A file that is there and does not hold {"enabled": true}
    reads as disabled, and that includes a torn, damaged or unreadable one.
    Somebody wrote the file, and it may have said off. A manager that writes
    to the charger is not turned back on by damage.
    """
    try:
        with open(path) as handle:
            value = json.load(handle)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(value, dict) and value.get("enabled") is True


def write_enabled(path, enabled, request_file):
    """Turn the manager on or off. Mode 0644, synced.

    Turning it off also removes the request file, so a request left waiting
    is withdrawn and not carried out later. The switch is written first and
    the request removed after it. In the other order, a controller pass
    between the two could read the switch still on and leave a request that
    stays. The request is removed even when the switch cannot be written,
    and the error is raised after. See "The off switch" above.

    Raises ValueError, and writes nothing, when `path` and `request_file`
    name the same file. Raises OSError when a file cannot be written or
    removed.
    """
    if not isinstance(enabled, bool):
        raise TypeError("enabled must be True or False, found %r" % (enabled,))
    if _same_file(path, request_file):
        raise ValueError("the switch file and the request file are both %s"
                         % path)
    try:
        files.write_json(path, {"enabled": enabled}, mode=0o644, durable=True)
    finally:
        if not enabled:
            _remove(request_file)

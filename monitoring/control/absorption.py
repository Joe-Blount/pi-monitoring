"""How long the charger holds absorption: the absorption time manager.

The charger holds its absorption voltage for up to its absorption time limit
and then drops to float. A lithium pack that is not full, or one that is due
a top balance, wants a long hold: the cells reach the top, and the balancing
circuit has time to work there. A full pack with no balance due wants a short
one, because hours at absorption voltage do a full pack no good.

This module decides the target and leaves a request for the charger's
collector, which owns the serial port and enforces limits of its own. It
reads no device and keeps no state. The controller passes in what it knows
and keeps what comes back.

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
    write_request(path, hours, next_id, now=now, boot=boot)
    if read_enabled(switch_path):
        return True
    _remove(path)
    return False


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

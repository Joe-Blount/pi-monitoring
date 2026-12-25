"""The one writer of the switches file.

The command line and the override page both change the operator's switches,
and both do it here. One writer means one answer to what a force looks like,
which expiry it carries, and which zone a local time is read in.

Every change is a read, a change and a write of the whole file. Two writers
doing that at once can each read the old file, and the second write then
drops the first change. So each change holds an exclusive lock on a file next
to the switches file for the whole of the read, the change and the write.
The lock is a separate file because the switches file itself is replaced by a
rename on every write, and a lock on a file that has been renamed away locks
nothing.
"""

import contextlib
import datetime
import fcntl
import math
import os
import time

from monitoring import duration
from monitoring.control import balance, files

STATES = ("on", "off")

#: Everything a stored force may say: on, off, or a held level.
FORCES = STATES + ("level",)

#: How a held level binds: exactly that level, never less service than it
#: (at least), or never more (at most).
BOUNDS = ("exactly", "at_least", "at_most")

#: The forms a local time is read in: the one the command line documents, and
#: the one a browser's date and time field sends.
LOCAL_TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M")

#: The longest an override that can add load may last, and the longest one
#: that only reduces load may last, in seconds, where the node file sets no
#: guard. The same as the guard's own defaults.
LONGEST_ADDING = 12 * 3600
LONGEST_SHED = 7 * 86400


class OverrideError(ValueError):
    """A change to the switches that is refused, with the reason."""


def _path(path):
    return files.SWITCHES if path is None else path


@contextlib.contextmanager
def _locked(path):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    # Read only is enough to hold the lock. A lock file made by one user can
    # then still be opened by another, which matters because the command
    # line runs as root and the page does not.
    # Never through a link: root changing the mode of whatever a link
    # pointed at would expose that file instead.
    descriptor = os.open(path + ".lock",
                         os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        _readable_by_all(descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _readable_by_all(descriptor):
    """Make a file every writer can open, whatever the creator's umask.

    Root under a strict umask would otherwise make a file only root can read,
    and the controller and the page, which run as telegraf, would then see no
    switches at all. Only the owner can change the mode, so a file another
    user made is left as it is.
    """
    try:
        os.fchmod(descriptor, 0o644)
    except OSError:
        pass


def _change(path, change):
    path = _path(path)
    with _locked(path):
        switches = files.read_switches(path)
        files.write_switches(change(switches), path)


def force(name, state, expires_epoch, path=None, known=None, brief=False,
          until_full=False):
    """Force one load on or off until a wall time.

    `brief` marks a force asked for under the low-battery guard's brief
    allowance.

    `known` is the set of load names a caller can vouch for. A name outside
    it is refused, so a typo cannot write a force that no load ever reads.
    """
    if state not in STATES:
        raise OverrideError("a force is 'on' or 'off', found %r" % (state,))
    if (isinstance(expires_epoch, bool)
            or not isinstance(expires_epoch, (int, float))
            or not math.isfinite(expires_epoch)):
        # A force with no backstop is the failure this whole design exists to
        # prevent: set during a trip, never cleared, and the battery flat.
        raise OverrideError("a force must carry a finite expiry")
    if known is not None and name not in known:
        raise OverrideError("%r is not a load on this node; the loads are %s"
                            % (name, ", ".join(sorted(known)) or "none"))

    def change(switches):
        loads = dict(switches["loads"])
        entry = {"force": state, "expires_epoch": float(expires_epoch)}
        if brief:
            entry["brief"] = True
        if until_full:
            entry["until_full"] = True
        if state == "on" and 0 < expires_epoch - time.time() <= (
                balance.SHORT_SECONDS + balance.SHORT_SLACK):
            # A push to top balance does not hold the load against it.
            entry["short"] = True
        loads[name] = entry
        return dict(switches, loads=loads)
    _change(path, change)


def hold_level(name, level, expires_epoch, path=None, levels=None,
               bound="exactly", brief=False, until_full=False):
    """Hold one sheddable load at a level of its ladder until a wall time.

    `bound` says how the level binds. Exactly runs the load as at that level
    whatever the battery says. At least runs it at that level or a shallower
    one, so the battery can only give it more. At most runs it at that level
    or a deeper one, so the battery can only shed it further. `brief` marks a
    hold asked for under the low-battery guard's brief allowance.
    `until_full` ends the hold early, when the bank reads full, as well as
    at its expiry.

    `levels` maps each load an operator can hold at a level to the levels
    its ladder has. A name or level outside it is refused, so a typo cannot
    write a hold that no load ever reads.
    """
    if (isinstance(expires_epoch, bool)
            or not isinstance(expires_epoch, (int, float))
            or not math.isfinite(expires_epoch)):
        raise OverrideError("a hold must carry a finite expiry")
    if bound not in BOUNDS:
        raise OverrideError("a hold binds as one of %s, found %r"
                            % (", ".join(BOUNDS), bound))
    if levels is not None:
        if name not in levels:
            raise OverrideError(
                "%r has no levels to hold; the loads that do are %s"
                % (name, ", ".join(sorted(levels)) or "none"))
        if level not in levels[name]:
            raise OverrideError("%r has no level %r" % (name, level))

    def change(switches):
        loads = dict(switches["loads"])
        entry = {"force": "level", "level": int(level), "bound": bound,
                 "expires_epoch": float(expires_epoch)}
        if brief:
            entry["brief"] = True
        if until_full:
            entry["until_full"] = True
        loads[name] = entry
        return dict(switches, loads=loads)
    _change(path, change)


def clear(name, path=None):
    """Remove the force on one load, if it has one."""
    def change(switches):
        loads = dict(switches["loads"])
        loads.pop(name, None)
        return dict(switches, loads=loads)
    _change(path, change)


def clear_if_unchanged(seen, path=None):
    """Remove each load's force only if the file still holds the one that
    was read, so a force written in between is kept.

    Returns False when the file cannot be read, so the caller can try
    again, and True otherwise."""
    def change(switches):
        loads = {name: entry for name, entry in switches["loads"].items()
                 if seen.get(name, object()) != entry}
        return dict(switches, loads=loads)
    path = _path(path)
    with _locked(path):
        switches = files.read_switches(path)
        if not switches["readable"]:
            # A file that cannot be read has nothing to remove, and writing
            # over it would replace whatever is in it.
            return False
        files.write_switches(change(switches), path)
        return True


def clear_all(path=None):
    """Remove every operator force. A lockout request is not a force and
    stays."""
    def change(switches):
        loads = {name: entry for name, entry in switches["loads"].items()
                 if not (isinstance(entry, dict) and "force" in entry)}
        return dict(switches, loads=loads)
    _change(path, change)


def clear_lockout(name, now, path=None):
    """End an irrigation load's lockout.

    Written as the moment it was asked for. The loop ends a lockout set
    before that moment, and a lockout set after it, by later failed starts,
    stands.
    """
    def change(switches):
        loads = dict(switches["loads"])
        loads[name + ".clear_lockout"] = {"at": float(now)}
        return dict(switches, loads=loads)
    _change(path, change)


def expired(switches, now_epoch):
    """The loads whose stored force no longer binds at `now_epoch`.

    A force with no readable expiry is among them. The controller already
    treats one as expired, so it holds nothing and only clutters the file.
    """
    names = []
    for name, entry in (switches.get("loads") or {}).items():
        if not isinstance(entry, dict) or "force" not in entry:
            continue
        expires = entry.get("expires_epoch")
        if (isinstance(expires, bool)
                or not isinstance(expires, (int, float))
                or now_epoch >= expires):
            names.append(name)
    return names


def prune_expired(now_epoch, path=None):
    """Remove every force that has passed its expiry.

    Only a caller that trusts its clock may ask. While the clock is
    untrusted a stored force-off still binds whatever its expiry says, so
    removing one on a wrong clock would release a load somebody held off.

    An unreadable file is left alone, and so is a file with nothing to
    remove, so a caller can ask on every pass without writing on every pass.
    """
    path = _path(path)
    with _locked(path):
        switches = files.read_switches(path)
        if not switches["readable"]:
            return
        names = expired(switches, now_epoch)
        if not names:
            return
        loads = {name: entry for name, entry in switches["loads"].items()
                 if name not in names}
        files.write_switches(dict(switches, loads=loads), path)


def set_shedding(enabled, path=None):
    """Let tiers shed loads, or hold every shed load on."""
    _change(path, lambda switches: dict(switches,
                                        shedding_enabled=bool(enabled)))


def set_auto_off(name, enabled, path=None, known=None):
    """Keep a load off while the loads it follows are off for long, or stop.

    `known` is the set of loads that can do it. A name outside it is refused,
    so a typo cannot write a setting that no load ever reads.
    """
    if known is not None and name not in known:
        raise OverrideError("%r has no auto off; the loads that have it are %s"
                            % (name, ", ".join(sorted(known)) or "none"))

    def change(switches):
        names = dict(switches.get("auto_off") or {})
        if enabled:
            names[name] = True
        else:
            names.pop(name, None)
        return dict(switches, auto_off=names)
    _change(path, change)


def start_push(started, longest, path=None, last_balance_time=None):
    """Start a push to top balance at `started`, to last `longest` seconds
    at most.

    Returns the push in force afterwards. One already stored that still
    runs is kept as it is, so asking twice does not move the end of the
    first. One that has ended, at its end or at a top balance recorded at
    `last_balance_time`, is replaced.

    Only a caller that trusts its clock may ask: the end is a wall time.
    """
    for value in (started, longest):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value)):
            raise OverrideError("a push must carry a finite start and length")
    if longest <= 0:
        raise OverrideError("a push must last some time")
    kept = {}

    def change(switches):
        held = switches.get("balance_push")
        state, _ = balance.push_status(held, last_balance_time, started,
                                       True, longest)
        if state != balance.RUNNING:
            held = {"started_epoch": float(started),
                    "expires_epoch": float(started) + float(longest)}
        kept["push"] = held
        return dict(switches, balance_push=held)
    _change(path, change)
    return kept["push"]


def stop_push(path=None):
    """End a push to top balance. Returns whether one was stored."""
    kept = {}

    def change(switches):
        kept["push"] = switches.get("balance_push")
        return dict(switches, balance_push=None)
    _change(path, change)
    return kept["push"] is not None


def end_push_if_unchanged(seen, path=None):
    """Remove the stored push only if the file still holds the one that was
    read, so a push started again in between is kept.

    Returns False when the file cannot be read, so the caller can try again,
    and True otherwise."""
    path = _path(path)
    with _locked(path):
        switches = files.read_switches(path)
        if not switches["readable"]:
            return False
        if switches.get("balance_push") == seen:
            files.write_switches(dict(switches, balance_push=None), path)
        return True


def expiry_for(text, now, what="the duration"):
    """The wall time a duration such as 15m from `now` reaches."""
    try:
        return now + duration.seconds(text, what)
    except duration.DurationError as exc:
        raise OverrideError(str(exc))


def shorten(expires, now, longest, adds_load, reason=None):
    """The expiry an override gets, and a sentence saying so when it is
    shorter than the one asked for.

    `longest` is the most the override may last, in seconds, or None for no
    limit. An expiry further off is cut to it, never refused. `reason` is
    the start of the sentence, with one %s for the length, when the usual one
    does not say why.
    """
    if longest is None or expires - now <= longest + 1:
        return expires, None
    if reason is None:
        reason = "An override that %s can last at most %%s" % (
            "can add load" if adds_load else "only reduces load")
    note = "%s. You asked for %s, so it was shortened to %s." % (
        reason % _span(longest), _span(expires - now), _span(longest))
    return now + longest, note


def _span(seconds):
    """A length of time in words: days, hours and minutes, to the minute."""
    minutes = max(int(round(seconds / 60.0)), 1)
    parts = []
    for unit, size in (("day", 1440), ("hour", 60), ("minute", 1)):
        count, minutes = divmod(minutes, size)
        if count:
            parts.append("%d %s%s" % (count, unit, "" if count == 1 else "s"))
    return " ".join(parts[:2])


def expiry_until(text, zone, forms=LOCAL_TIME_FORMATS):
    """The wall time a local time at the site names.

    Read in the site's zone, never the machine's. A Pi left at the default
    zone runs in UTC, hours away from the site.
    """
    for form in forms:
        try:
            when = datetime.datetime.strptime(text, form)
        except (TypeError, ValueError):
            continue
        return when.replace(tzinfo=zone).timestamp()
    raise OverrideError(
        "a local time is written as \"YYYY-MM-DD HH:MM\", found %r" % (text,))

"""Turn a node file into lines of InfluxDB line protocol.

Everything here is about behaving the same way for every driver, especially
when something fails. A device that cannot be read must produce a message on
standard error and must not take the other devices down with it: a dead five
dollar sensor should never stop a site reporting.

The one rule that shapes the rest: every declared device produces output every
interval. A disabled device publishes `enabled=0.0` and nothing else.
Therefore silence always means failure, never intent.
"""

import sys
import threading
import time

from . import calibration, lineproto
from . import drivers as driver_registry
from .control import clock as control_clock
from .control import files as control_files
from .control import location as control_location
from .drivers.base import DriverError, Point, Unchanged


class Result:
    """What came of asking one device for a reading."""

    def __init__(self, device, lines=None, error=None, skipped=False,
                 stamp=None, trusted=True):
        self.device = device
        self.lines = lines or []
        self.error = error
        self.skipped = skipped
        #: When this reading was taken, in nanoseconds. Carried so a failure
        #: point can be stamped at the moment the failure was established
        #: rather than at the moment the collection began.
        self.stamp = stamp
        #: Whether the wall clock was trusted when the stamp was taken.
        self.trusted = trusted

    @property
    def ok(self):
        return self.error is None


def _now_ns():
    return int(time.time() * 1e9)


#: Added, as 1.0, to every line written while the wall clock is not trusted.
#:
#: Every line carries the wall time it was taken at, and telegraf stamps a
#: line that carries none with the same clock, so leaving the stamp off moves
#: nothing. A machine that comes up with a restored or reset clock therefore
#: writes its readings at a time that is wrong, often into a stretch that
#: already holds real data or into the outage that preceded the boot. The
#: readings still go out, because a site that stops reporting over its clock
#: is worse off than one whose suspect points are marked, and the mark is
#: what lets a query or a person leave them out. Absent means trusted.
CLOCK_FLAG = "clock_untrusted"


def clock_trusted():
    """Whether the wall clock can be trusted to stamp a reading.

    The controller's own test: the time synchronisation daemon says it has
    synchronised, or the clock hardware reads no earlier than the latest
    time the controller has trusted. A test that cannot be made counts as
    untrusted, because the mark costs a point nothing.
    """
    try:
        return bool(control_clock.assess(
            high_water=control_files.read_high_water()))
    except Exception:
        return False


def _marked(fields, trusted):
    """The fields, with the clock mark added when the clock is not trusted."""
    if trusted:
        return fields
    marked = dict(fields)
    marked[CLOCK_FLAG] = 1.0
    return marked


def build_driver(device):
    """Instantiate the driver a device declares."""
    cls = driver_registry.get(device.driver)
    params = device.params
    if cls.needs_location:
        # Replaces anything by this name in the node file, and is only called
        # when the driver wants the position. A machine whose location file
        # is not written yet builds and lists its devices like any other.
        params = dict(params, locate=control_location.read)
    return cls(device.name, params, device.tags)


#: Field names the runner adds to every point. No driver may use one: the
#: same name carrying a float from one device and a string from another is a
#: type conflict, and InfluxDB rejects the second. A test enforces this.
RESERVED_FIELDS = ("ok", "error_message", "enabled", CLOCK_FLAG)

#: Longest failure reason written to standard error. telegraf truncates a
#: command's stderr at 512 bytes in total, so several long messages would push
#: each other out. The full reason goes into the published point instead,
#: where there is no such limit.
STDERR_REASON = 140


def point(node, device, fields, now_ns, tags=None, trusted=True):
    """Render one reading as line protocol, with calibration applied.

    Every reading carries ok=1.0 so that a dashboard can ask whether a device
    is working without inferring it from which fields happen to be present.

    `tags` replaces the device's own when a reading is one of several series
    the device reports; see `points`. `trusted` false marks the line with
    CLOCK_FLAG.
    """
    corrected = calibration.apply(fields, device.calibration)
    corrected = _marked(dict(corrected), trusted)
    corrected.setdefault("ok", 1.0)
    return lineproto.line(node.measurement,
                          device.tags if tags is None else tags,
                          corrected, now_ns)


def points(device, reading):
    """Every point one reading carries, each with its whole tag set.

    A dict is the common case: one point, tagged as the device. A list of
    Point is a device that reports several series, and each carries the
    device's tags and then its own. Two points on one series would replace
    each other at the database with no error anywhere, and a point tag that
    replaced one the node file set would do the same to the series, so both
    are refused rather than written.
    """
    if isinstance(reading, dict):
        return [(device.tags, reading)]
    out = []
    seen = set()
    for one in reading or []:
        if not isinstance(one, Point):
            raise DriverError(
                "the driver returned a %s where a reading was expected"
                % type(one).__name__)
        taken = sorted(set(one.tags) & set(device.tags))
        if taken:
            raise DriverError(
                "the driver sets tag(s) %s, which the node file already sets "
                "for this device" % ", ".join(taken))
        # Compared as written: a tag goes out as escaped text, and one with
        # no value is not written at all.
        key = tuple(sorted(
            (lineproto.escape_key(str(name)), lineproto.escape_key(str(value)))
            for name, value in one.tags.items()
            if value is not None and value != ""))
        if key in seen:
            raise DriverError(
                "the driver returned two points on one series, %s"
                % (",".join("%s=%s" % pair for pair in key) or "the device's own"))
        seen.add(key)
        tags = dict(device.tags)
        tags.update(one.tags)
        out.append((tags, one.fields))
    return out


def failure_point(node, device, reason, now_ns, trusted=True):
    """What a device publishes when it could not be read.

    A failure that exists only in a log file on a machine at the end of a
    track is very nearly as silent as no failure at all. Publishing it puts
    the fault on the same dashboard as the data, and the reason is a field
    rather than a tag, so a changing string costs nothing.
    """
    return lineproto.line(
        node.measurement, device.tags,
        _marked({"ok": 0.0, "error_message": str(reason)}, trusted), now_ns)


def disabled_point(node, device, now_ns, trusted=True):
    """What a deliberately disabled device publishes.

    It publishes something rather than nothing, so that an absence of data is
    always a failure and never a decision somebody made months ago.
    """
    return lineproto.line(node.measurement, device.tags,
                          _marked({"enabled": 0.0}, trusted), now_ns)


#: Said once per process. A warning on every device every interval would
#: bury the readings it is printed beside.
_CACHE_COMPLAINED = False


def _cache(node, device, fields):
    """Hand a good reading to load control, if this node has any.

    Only a successful read is published. A failed or disabled one leaves the
    previous record alone to age out, which is the whole staleness mechanism:
    refreshing the stamp without refreshing the value would make a dead
    sensor look current forever and there would be nothing for `stale_after`
    to measure.

    Only on a node that declares a control block, so a collector on a machine
    that controls nothing writes nothing. Declared rather than enabled,
    because a dry run before switching control on needs the cache populated
    to have anything to decide about.

    Calibrated, because `point` calibrates too and the controller must act on
    the same numbers the database shows. A node file's thresholds are set by
    somebody reading a dashboard, so a controller working from raw values
    would be comparing against bounds chosen for corrected ones. Applied here
    from the raw fields rather than by reusing a corrected dict, because
    scale and offset are not idempotent and applying them twice would square
    the scale.

    A cache that cannot be written must never cost a reading: the point
    reaching the database is the job, and the cache is a convenience for a
    process on the same machine that is offered another one in seconds. But
    it says so once, because a cache that has never worked and a cache that
    is working look identical from outside. The usual cause is ownership: a
    hand run as root creates the directory, and the service can then never
    write it.
    """
    if not node.control:
        return
    try:
        control_files.publish_reading(
            calibration.apply(fields, device.calibration), device.name)
    except Exception as exc:
        global _CACHE_COMPLAINED
        if not _CACHE_COMPLAINED:
            _CACHE_COMPLAINED = True
            sys.stderr.write(
                "cannot write the reading cache, so load control is working "
                "from nothing: %s\n" % exc)


def _cache_series(node, device, series):
    """Hand the device's own reading to load control.

    The cache is keyed by device name alone, so a series the device tags
    apart from itself has no place in it. The device's own reading is the
    point carrying exactly the device's tags, and that is the one cached.
    """
    for tags, fields in series:
        if tags == device.tags:
            _cache(node, device, fields)


def read_device(node, device, now_ns=None, clock=None, trusted=None):
    """Read one device. Never raises for a device fault.

    The reading is stamped when it completes, not when the collection
    started. Those are the same thing for a sensor read in a millisecond and
    very different for a Bluetooth pack that takes nine seconds: one
    timestamp for a whole collection claims two devices were measured
    together when they were tens of seconds apart, and a ratio computed from
    the pair then measures the gap rather than the batteries.

    `now_ns` pins the stamp, for a caller that genuinely wants one time for
    everything. `clock` replaces the source of time, which is what a test
    should do, because then production and the test take the same path.
    `trusted` says whether that time can be trusted, and is judged here
    when not given. A failure point is marked by the caller that renders it,
    from Result.trusted.
    """
    clock = _now_ns if clock is None else clock
    trusted = clock_trusted() if trusted is None else bool(trusted)

    def stamp():
        return clock() if now_ns is None else now_ns

    if not device.enabled:
        at = stamp()
        return Result(device, lines=[disabled_point(node, device, at, trusted)],
                      skipped=True, stamp=at, trusted=trusted)

    driver = None
    try:
        driver = build_driver(device)
        reading = driver.read()
        series = points(device, reading)
        if not any(value is not None for _, fields in series
                   for value in fields.values()):
            # Every reading carries ok=1.0, so without this check a driver
            # that returned nothing would publish a point saying the device is
            # healthy and carrying no measurement at all. A read that produced
            # no value is a failed read.
            raise DriverError("the device returned no usable values")
        at = stamp()
        # Rendered before the cache is written, so a value the database
        # refuses, such as NaN, fails the read and reaches neither.
        lines = [point(node, device, fields, at, tags, trusted)
                 for tags, fields in series]
        if not isinstance(reading, Unchanged):
            _cache_series(node, device, series)
        return Result(device, lines=lines, stamp=at, trusted=trusted)
    except DriverError as exc:
        return Result(device, error=str(exc), stamp=stamp(), trusted=trusted)
    except Exception as exc:  # a driver bug must not look like a dead sensor
        return Result(device, error="%s: %s" % (type(exc).__name__, exc),
                      stamp=stamp(), trusted=trusted)
    finally:
        if driver is not None:
            try:
                driver.close()
            except Exception:
                pass


def poll_devices(node, speed="all"):
    """The poll devices a collector should read.

    Slow devices are separated because they share a process and a timeout with
    the fast ones. A Bluetooth pack that cannot be reached holds the process
    until telegraf kills it, and the kill discards every reading taken before
    it.

    "all" keeps the old behaviour for a node with nothing slow on it.
    """
    from . import drivers as _registry

    def is_slow(device):
        try:
            return bool(_registry.get(device.driver).slow_read)
        except Exception:
            return False

    devices = node.by_mode("poll")
    if speed == "fast":
        return [d for d in devices if not is_slow(d)]
    if speed == "slow":
        return [d for d in devices if is_slow(d)]
    return devices


def _new_lock():
    """The lock that keeps concurrent writes from interleaving.

    A named function rather than a bare constructor so a test can see that
    the writes are taken under it. That guarantee has no black-box proxy: a
    write to an in-memory stream is atomic under the interpreter lock and so
    never interleaves in a test, while a write to the real pipe telegraf
    reads is not, and what is at stake is half a line of protocol, which
    telegraf rejects as a malformed point. "Usually fine" is not the
    standard, so the mechanism is asserted instead of the symptom.
    """
    return threading.Lock()


def poll(node, now_ns=None, out=None, err=None, speed="all", clock=None,
         concurrent=False):
    """Read poll-mode devices in this one process.

    One process per interval rather than one per device. Several interpreters
    starting on the same tick is enough load on a single-board computer to
    disturb a bit-banged sensor that is being read at the same moment, and the
    sensor is always the one that loses.

    With `concurrent`, the devices are read at the same time rather than one
    after another. The appeal is that a group whose cost is waiting should
    cost as long as its slowest member rather than the sum.

    It does not work out that way on the hardware here, which is why it is off
    by default and has to be asked for. Measured on two Bluetooth packs, it
    loses most of the reads and takes longer than reading them in turn. The
    measurement is ours; the mechanism is not proven. The likeliest account
    is that one adapter is shared: the drivers hand bleak a bare address,
    bleak resolves an uncached address by discovery, and a connection
    attempted while the adapter is busy with the other peer fares badly.
    The numbers are in deploy/telegraf.d/monitoring-slow.conf, beside the
    command that does not use it.

    The flag stays because the obstacle is the radio rather than this code,
    and a site with a second adapter, or a driver that caches its address,
    would not have it. The cheap sensors have nothing to gain either way: they
    are read in milliseconds, and starting several at once is the kind of
    contention the one-process rule above exists to avoid.

    Returns the number of lines written, which is what decides the exit
    code: anything written is worth keeping, including a point that reports a
    failure.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    devices = poll_devices(node, speed)
    written = 0
    lock = _new_lock()
    # Judged once per collection, not per device: the devices are read
    # within seconds of each other, and the test reads files.
    trusted = clock_trusted()
    if not trusted:
        err.write("the wall clock is not trusted, so this collection's lines "
                  "carry %s=1.0\n" % CLOCK_FLAG)

    def emit(device, result):
        """Write one device's outcome. Holds the lock, so lines never
        interleave when several reads finish together."""
        nonlocal written
        with lock:
            if result.ok:
                for one in result.lines:
                    out.write(one + "\n")
                    written += 1
            else:
                # Both: the point so it reaches a dashboard, the log line so
                # it reaches whoever is reading journalctl at the time.
                out.write(failure_point(node, device, result.error,
                                        result.stamp, result.trusted) + "\n")
                written += 1
                err.write("device %s (%s): %s\n"
                          % (device.name, device.driver,
                             str(result.error)[:STDERR_REASON]))

            # Flushed as each device finishes, not once at the end. Standard
            # output to a pipe is block buffered, so a process killed on
            # timeout would otherwise lose every reading already taken,
            # including the points reporting the failures.
            out.flush()
            err.flush()

    def work(device):
        emit(device, read_device(node, device, now_ns, clock, trusted))

    if concurrent and len(devices) > 1:
        workers = [threading.Thread(target=work, args=(device,), daemon=True)
                   for device in devices]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
    else:
        for device in devices:
            work(device)

    with lock:
        out.flush()
        err.flush()
    return written


def stream_device(node, device, out=None, err=None, max_readings=None,
                  sleep=time.sleep, clock=time.time, trusted=None):
    """Run a resident driver, printing each reading as it arrives.

    This is what telegraf's execd plugin runs: one long-lived process per
    device, which is the right shape for anything that talks when it feels
    like it rather than when it is asked.

    Output is flushed per line. A buffered stream would hold readings until
    the buffer filled, which on a sensor reporting every thirty seconds means
    data arriving in clumps hours late.

    A failure ends the process rather than being retried here. telegraf
    restarts an execd child after its restart delay, so the retry logic
    already exists and does not need writing twice. Returns an exit code.

    The clock is judged afresh for each reading, by `trusted` when given and
    by clock_trusted otherwise, because a resident process outlives the
    moment the clock becomes trusted.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    judge = clock_trusted if trusted is None else trusted

    if not device.enabled:
        # A disabled resident device still reports, on the same cadence it
        # would have used, so that an absence of data never means "somebody
        # turned this off months ago".
        interval = device.interval or 30.0
        emitted = 0
        while max_readings is None or emitted < max_readings:
            out.write(disabled_point(node, device, int(clock() * 1e9),
                                     judge()) + "\n")
            out.flush()
            emitted += 1
            if max_readings is not None and emitted >= max_readings:
                break
            sleep(interval)
        return 0

    driver = None
    try:
        driver = build_driver(device)
        emitted = 0
        for reading in driver.stream():
            series = points(device, reading)
            at = int(clock() * 1e9)
            sure = judge()
            # Every line rendered before any is written or cached, so a value
            # the database refuses reaches neither the database nor the cache.
            lines = [point(node, device, fields, at, tags, sure)
                     for tags, fields in series]
            for one in lines:
                out.write(one + "\n")
            out.flush()
            _cache_series(node, device, series)
            out.flush()
            emitted += 1
            if max_readings is not None and emitted >= max_readings:
                return 0
        err.write("device %s (%s): the device stopped sending\n"
                  % (device.name, device.driver))
        return 1
    except DriverError as exc:
        err.write("device %s (%s): %s\n" % (device.name, device.driver, exc))
        return 1
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        err.write("device %s (%s): %s: %s\n"
                  % (device.name, device.driver, type(exc).__name__, exc))
        return 1
    finally:
        err.flush()
        if driver is not None:
            try:
                driver.close()
            except Exception:
                pass


def collector_holding(device):
    """The process id of the resident collector reading this device, or None.

    A resident device is owned by a long-running collector that holds its
    serial port or its GPIO line. Probing it from here does not report a
    fault, it creates one: the running collector loses the resource it was
    holding, exits, and restarts. That happened, and it read as two failures
    on a node where nothing was wrong.

    A resident device with no collector IS a fault, and still probes.
    """
    if device.mode != "resident":
        return None

    import glob
    import os

    for entry in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(entry, "rb") as handle:
                parts = handle.read().split(b"\0")
        except OSError:
            continue
        words = [p.decode("utf-8", "replace") for p in parts if p]
        if not any(w.endswith("collect") for w in words):
            continue
        if device.name in words and "--stream" in words:
            try:
                return int(os.path.basename(os.path.dirname(entry)))
            except ValueError:
                return None
    return None


def check(node, out=None):
    """Probe every declared device without taking a reading.

    The bring-up tool. It confirms an address answers, an id exists, a serial
    path resolves. A failure here is a warning, not a refusal: a dead sensor
    must never block a software update at a site nobody can reach.

    Returns the number of devices that failed.
    """
    out = sys.stdout if out is None else out
    failures = 0

    for device in node.devices:
        if not device.enabled:
            out.write("  skip  %-16s disabled in configuration\n" % device.name)
            continue
        try:
            driver = build_driver(device)
        except DriverError as exc:
            failures += 1
            out.write("  FAIL  %-16s %s\n" % (device.name, exc))
            continue
        held_by = collector_holding(device)
        if held_by is not None:
            # Probing would mean claiming a serial port or a GPIO line that
            # the running collector already holds. That does not report a
            # fault, it CAUSES one: the collector loses its resource, exits,
            # and restarts. So the collector's existence is the check.
            out.write("  ok    %-16s held by its collector, pid %d, which is "
                      "what should be happening\n" % (device.name, held_by))
            continue
        try:
            detail = driver.check()
            out.write("  ok    %-16s %s\n" % (device.name, detail))
        except DriverError as exc:
            failures += 1
            out.write("  FAIL  %-16s %s\n" % (device.name, exc))
        except Exception as exc:
            failures += 1
            out.write("  FAIL  %-16s %s: %s\n" % (device.name, type(exc).__name__, exc))
        finally:
            try:
                driver.close()
            except Exception:
                pass

    out.flush()
    return failures


def listing(node, out=None):
    """Print what this node declares, which is often enough to spot a typo."""
    out = sys.stdout if out is None else out
    out.write("%s / %s  ->  measurement %s\n"
              % (node.site, node.node, node.measurement))
    if node.tags:
        out.write("  tags: %s\n"
                  % ", ".join("%s=%s" % kv for kv in sorted(node.tags.items())))
    for device in node.devices:
        state = "" if device.enabled else "  [disabled]"
        # Shown as informational: telegraf schedules the single poll command,
        # so a per-device interval on a poll device describes an intention
        # rather than what happens.
        if device.interval is None:
            interval = ""
        elif device.mode == "poll":
            interval = "  (telegraf sets the rate)"
        else:
            interval = "  every %gs" % device.interval
        out.write("  %-16s %-12s %-11s%s%s\n"
                  % (device.name, device.driver, device.mode, interval, state))
    if node.control:
        state = "enabled" if node.control.get("enabled") else "disabled"
        loads = ", ".join(sorted(node.control.get("loads") or {})) or "none"
        out.write("  control: %s, loads: %s\n" % (state, loads))
    out.flush()

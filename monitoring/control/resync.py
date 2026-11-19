"""When the shunt's state of charge should be set to 100%.

The shunt counts amp-hours and drifts. A bank that is full says so in three
places at once: the shunt reads a high voltage, its current has fallen to
nothing or a small tail, and the pack's own BMS reports 100%. When all three
hold together, and hold for a while, the shunt's count is the figure that is
wrong if it reads lower.

This module only decides. It reads no clock and touches no file, and it
sends nothing to the shunt: it publishes whether a reset is due, so the
decision can be watched against real charge curves before anything acts on
it. The loop gives it each pass's readings and monotonic time.

A condition counts only on a fresh reading. A source that goes quiet, or a
value that leaves its limit for one reading, starts the hold again. The hold
that holds is the first three conditions: the bank reads full. Once it has
held, a reset is due whenever the shunt reads under its limit.

Nothing here is kept across a restart of the controller: after one, the
bank has to read full for the whole hold again before a reset is due.
"""


def _number(readings, source, max_age):
    reading = readings.get(source["device"]) or {}
    value = (reading.get("fields") or {}).get(source["field"])
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not reading.get("age_seconds", float("inf")) <= max_age:
        return None
    return float(value)


class Resync:
    """One node's reset detector.

    `spec` is the node file's resync block, as spec.load_resync returns it.
    """

    def __init__(self, spec):
        self.spec = spec
        self._since = None
        self._due = False
        self._due_at = None
        self._stamped = False
        self._fresh = False
        self._last = None
        self._due_mono = None

    def lost(self):
        """Forget the hold, for a pass this detector could not take."""
        self._since = None
        self._due = False
        self._stamped = False
        self._fresh = False
        self._last = None
        self._due_mono = None

    def observe(self, mono, wall, readings):
        """Take one pass's readings. `wall` is the epoch on a trusted clock,
        or None."""
        spec = self.spec
        age = spec["stale_after"]
        volts = _number(readings, spec["shunt_volts"], age)
        amps = _number(readings, spec["shunt_amps"], age)
        shunt_soc = _number(readings, spec["shunt_soc"], age)
        pack_soc = _number(readings, spec["pack_soc"], age)

        previous, self._last = self._last, mono
        self._fresh = None not in (volts, amps, shunt_soc, pack_soc)
        full = (self._fresh
                and volts > spec["volts_above"]
                and abs(amps) <= spec["amps_within"]
                and pack_soc >= spec["pack_soc_at_least"])
        if not full:
            self._since = None
            self._due = False
            self._stamped = False
            return
        # Passes further apart than a reading may be old leave a gap no
        # reading vouches for.
        if self._since is None or mono - previous > spec["stale_after"]:
            self._since = mono
        held = mono - self._since >= spec["hold"]
        self._due = held and shunt_soc < spec["shunt_soc_below"]
        if not self._due:
            self._stamped = False
            self._due_mono = None
            return
        if self._due_mono is None:
            self._due_mono = mono
        if not self._stamped and wall is not None:
            # Stamped once the clock can be trusted, back to the pass the
            # reset became due on, so a due that began before the clock was
            # trusted still gets its true moment.
            self._due_at = wall - (mono - self._due_mono)
            self._stamped = True

    def fields(self, mono):
        """The published fields: whether every reading is fresh, how long the
        bank has read full, whether a reset is due, and when it last became
        due."""
        out = {
            "resync_readings_fresh": 1.0 if self._fresh else 0.0,
            "resync_full_seconds": 0.0 if self._since is None
            else float(mono - self._since),
            "resync_due": 1.0 if self._due else 0.0,
        }
        if self._due_at is not None:
            out["resync_due_at"] = float(self._due_at)
        return out

"""The low-battery guard: what an operator can no longer ask for.

An override that adds load, such as forcing a load on or keeping it at least
at a level, spends charge the battery may not have. A misclick, or a stranger
on the network, could otherwise run a bank flat. The guard reads the charge
and says what overrides are allowed:

- open: the charge is above the limit and every override works.
- limited: the charge is at or under the limit. An override that adds load
  is refused, except one brief override, once in a cooldown. The brief
  window covers every load, so it is one window for the node.
- closed: the charge is under the block level, or no charge reading is
  fresh. No override that adds load is allowed.

The shedding switch counts as an override that adds load when it is off. While
the guard blocks on a charge reading, the decision reads shedding as on, and
the loop writes it back on once a fresh reading is at or under the limit.
While no charge reading is fresh, the switch is left as it was in effect.

An override is removed from the switches file only on a fresh reading at or
under the limit. While the charge is unknown, or the limit is held between
the limit and the re-arm level, it is ignored and left, so a gap in the
readings deletes nothing. While the charge is unknown, a load already running
keeps it as it was, so a gap alone does not cycle the load.

An override that sheds load is allowed in every zone. The floor on a cell's
voltage is decided before any override and is never touched here.

The pack's own figure is read whenever it is fresh, and the shunt's only when
it is not. The shunt drifts, and a known drift is never trusted over a known
good reading. Nothing is compared between the two.

Once the charge falls to the limit the limit stays until the charge
reaches the re-arm level, so a charge that wavers around the limit does not
open and close it. A guard with no history starts limited, so a restart at a
low charge does not open it. The limit and the time of the last brief
override are kept in the loop's boot-scoped state. After a reboot, which
clears that state, the cooldown counts from the first pass.

Nothing here reads a clock or a file. The caller passes the readings and the
monotonic time.
"""

OPEN, LIMITED, CLOSED = 0, 1, 2


def _fresh(readings, source, stale_after):
    record = readings.get(source["device"]) if source else None
    if not record or record.get("age_seconds", float("inf")) > stale_after:
        return None
    value = record.get("fields", {}).get(source["field"])
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    # Not a charge: NaN, infinity, or outside 0 to 100.
    if not 0.0 <= value <= 100.0:
        return None
    return value


def expands(entry, battery_tier=None):
    """Whether a stored override can add load.

    A force on and a minimum level always can, since either may bind later
    when the battery sheds deeper. A cap never does. A level held exactly adds load only while
    it is shallower than the level the battery has put the load at, so it
    needs `battery_tier`; without one it is not counted.
    """
    if not isinstance(entry, dict):
        return False
    force = entry.get("force")
    if force == "on":
        return True
    if force != "level":
        return False
    level = entry.get("level")
    bound = entry.get("bound")
    if bound == "at_least":
        return True
    if bound == "at_most":
        return False
    return (battery_tier is not None and isinstance(level, int)
            and not isinstance(level, bool) and level < battery_tier)


class Guard:
    def __init__(self, spec):
        self.spec = spec
        self.zone = CLOSED
        self.charge = None
        self.known = False
        self.source = None
        self._limited = True
        self._window_end = None
        self._last_brief = None
        self._since_start = False

    def assume_recent_brief(self):
        """Count the cooldown from the first pass. For a guard that has no
        record of the last brief override, such as after a reboot, which
        clears the monotonic clock the record was kept on."""
        self._since_start = True

    def snapshot(self):
        """What a restart of the loop keeps, for the state file."""
        return {"limited": self._limited, "window_end": self._window_end,
                "last_brief": self._last_brief}

    def restore(self, held):
        """Take back what `snapshot` returned, ignoring what is not a
        number or a boolean."""
        if not isinstance(held, dict):
            return
        if isinstance(held.get("limited"), bool):
            self._limited = held["limited"]
        for key, attribute in (("window_end", "_window_end"),
                               ("last_brief", "_last_brief")):
            value = held.get(key)
            if (isinstance(value, (int, float))
                    and not isinstance(value, bool) and value == value):
                setattr(self, attribute, float(value))

    def observe(self, mono_now, readings, asked_brief):
        """Work out the zone for this pass.

        `asked_brief` is whether an override that adds load is stored
        marked as a brief one. Returns the zone.
        """
        spec = self.spec
        charge = source = None
        for key in ("pack_soc", "shunt_soc"):
            charge = _fresh(readings, spec["sources"].get(key),
                            spec["stale_after"])
            if charge is not None:
                source = key
                break
        self.charge, self.source = charge, source
        self.known = charge is not None
        if self._since_start:
            self._since_start = False
            if self._last_brief is None:
                self._last_brief = mono_now

        if charge is None:
            # The limit is left as it was: a gap in the readings neither
            # sets it nor lifts it.
            self._window_end = None
            self.zone = CLOSED
            return self.zone
        if charge <= spec["limit_below_pct"]:
            self._limited = True
        elif charge >= spec["rearm_pct"]:
            self._limited = False
        if charge < spec["block_below_pct"]:
            self._window_end = None
            self.zone = CLOSED
        elif not self._limited:
            self._window_end = None
            self.zone = OPEN
        else:
            self.zone = LIMITED
            if self._window_end is not None and mono_now >= self._window_end:
                self._window_end = None
            if (asked_brief and self._window_end is None
                    and self.brief_wait(mono_now) == 0):
                self._window_end = mono_now + spec["brief"]
                self._last_brief = mono_now
        return self.zone

    @property
    def low(self):
        """Whether a fresh reading is at or under the limit, which is when an
        override that adds load is removed and not only ignored."""
        return (self.charge is not None
                and self.charge <= self.spec["limit_below_pct"])

    def blocked(self, mono_now):
        """Whether overrides that add load are refused on this pass."""
        if self.zone == OPEN:
            return False
        return not (self.zone == LIMITED and self._window_end is not None
                    and mono_now < self._window_end)

    def brief_wait(self, mono_now):
        """Seconds until a brief override may be started, 0 when it may."""
        if self._last_brief is None:
            return 0.0
        return max(0.0, self._last_brief + self.spec["brief_cooldown"]
                   - mono_now)

    def brief_left(self, mono_now):
        if self._window_end is None:
            return 0.0
        return max(0.0, self._window_end - mono_now)

    def fields(self, mono_now):
        out = {"guard_zone": float(self.zone),
               "guard_brief_left_seconds": self.brief_left(mono_now),
               "guard_brief_wait_seconds": self.brief_wait(mono_now)}
        if self.charge is not None:
            out["guard_charge_pct"] = self.charge
            out["guard_charge_source"] = self.source
        return out

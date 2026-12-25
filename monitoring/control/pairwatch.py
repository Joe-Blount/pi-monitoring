"""Whether the packs without a meter of their own carry their share.

Some packs have no meter. Their current is what is left of the bank's
current once the metered pack's is taken away. When such a pack's protection
opens, that difference falls to the meters' small offset and stays there,
while the bank's voltage reads as normal. Nothing else on the node shows it.

The watch keeps a window of the samples taken while the bank carries at least
`min_amps` in either direction. For each sample, the metered pack's current is
taken in the bank's direction. The share the other packs carry is one minus
the sum of those currents over the sum of the bank's, as a percent. It is
quiet when the window spans at least `quiet_for` and the share is under
`quiet_below_pct`. It is back when the window spans at least `back_for` and
the share is at or above `back_above_pct`. In between, and while the window
holds too little, the flag keeps what it was.

Nothing is kept across a restart: after one, the flag reads unknown until
the bank has carried the current for `back_for`, or for `quiet_for` when it
is quiet. The watch reads no file and publishes only fields.
"""

import collections
import math

#: Every field the watch publishes. The share is left out while the window
#: holds nothing, and the flag until it has been decided once.
PUBLISHED_FIELDS = ("pair_share_pct", "pair_quiet")


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


class Watch:
    def __init__(self, spec):
        self.spec = spec
        self._window = collections.deque()
        self._last_taken = {}
        self.quiet = None

    def reading(self, readings, source):
        """The value of `source` when its reading is no older than the
        block's `stale_after`, and the stamp it was taken at, or (None,
        None)."""
        record = readings.get(source["device"]) or {}
        age = record.get("age_seconds")
        value = (record.get("fields") or {}).get(source["field"])
        if (not _finite(age) or age > self.spec["stale_after"]
                or not _finite(value)):
            return None, None
        return float(value), record.get("taken_at")

    def step(self, readings, mono_now):
        """Take this pass's readings and return the fields to publish."""
        spec = self.spec
        bank, bank_at = self.reading(readings, spec["bank"])
        pack, pack_at = self.reading(readings, spec["pack"])
        # A reading counts once however many passes see it.
        fresh = (bank is not None and pack is not None
                 and (bank_at, pack_at) != self._last_taken.get("both"))
        if fresh:
            self._last_taken["both"] = (bank_at, pack_at)
            if abs(bank) >= spec["min_amps"]:
                direction = 1.0 if bank > 0 else -1.0
                self._window.append((mono_now, abs(bank), pack * direction))
        longest = max(spec["quiet_for"], spec["back_for"])
        while self._window and mono_now - self._window[0][0] > longest:
            self._window.popleft()
        out = {}
        if not self._window:
            return self._with_flag(out)
        total = sum(sample[1] for sample in self._window)
        carried = sum(sample[2] for sample in self._window)
        share = 100.0 * (1.0 - carried / total)
        out["pair_share_pct"] = share
        span = self._window[-1][0] - self._window[0][0]
        if span >= spec["quiet_for"] and share < spec["quiet_below_pct"]:
            self.quiet = True
        elif span >= spec["back_for"] and share >= spec["back_above_pct"]:
            self.quiet = False
        return self._with_flag(out)

    def _with_flag(self, out):
        if self.quiet is not None:
            out["pair_quiet"] = 1.0 if self.quiet else 0.0
        return out

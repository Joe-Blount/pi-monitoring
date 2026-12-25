"""Whether the packs without a meter of their own carry their share.

Some packs have no meter. Their current is what is left of the bank's
current once the metered pack's is taken away. When such a pack's protection
opens, that difference falls to the meters' small offset and stays there,
while the bank's voltage reads as normal. Nothing else on the node shows it.

The watch keeps the samples taken while the bank carries at least
`min_amps` in either direction. A sample counts once however many passes see
it. For each sample, the metered pack's current is taken in the bank's
direction. The share the other packs carry over a stretch is one minus the
sum of those currents over the sum of the bank's, as a percent.

It is quiet when the share over the last `quiet_for` is under
`quiet_below_pct`. It is back when the middle of the per-sample shares over
the last `back_for` is at or above `back_above_pct`. The middle, not the
sum, because one sample taken just after a load step can pair the new bank
current with a pack reading from before it, and a sum over few samples would
follow that one sample. A stretch is judged only when its samples cover at
least three quarters of it and number at least a few. The time between two
samples counts as covered up to MAX_GAP, so hours at a low bank current do
not count as time spent watching. Otherwise, and between the two limits, the
flag keeps what it was.

Nothing is kept across a restart: after one, the flag reads unknown until a
stretch has been covered. The watch reads no file and publishes only fields.
"""

import collections
import math
import statistics

#: Every field the watch publishes. The share is left out while the window
#: holds nothing, and the flag until it has been decided once.
PUBLISHED_FIELDS = ("pair_share_pct", "pair_quiet")

#: The most a gap between two samples counts as time watched, in seconds.
MAX_GAP = 120.0

#: How much of a stretch its samples must cover for it to be judged.
COVERAGE = 0.75

#: The fewest samples a stretch is judged on, and how many per this many
#: seconds of it are wanted beyond that.
MIN_SAMPLES = 3
SECONDS_PER_SAMPLE = 240.0

#: The fewest samples the back stretch is judged on.
MIN_BACK_SAMPLES = 5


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

    def _stretch(self, now, seconds, middle=False):
        """The share, in percent, over the last `seconds`, or None when the
        samples there cover too little of it. With `middle`, the middle of
        the per-sample shares in place of the share of the sums."""
        samples = [sample for sample in self._window
                   if now - sample[0] <= seconds]
        wanted = max(MIN_BACK_SAMPLES if middle else MIN_SAMPLES,
                     int(seconds / SECONDS_PER_SAMPLE))
        if len(samples) < wanted:
            return None
        covered = sum(min(later[0] - earlier[0], MAX_GAP)
                      for earlier, later in zip(samples, samples[1:]))
        if covered < COVERAGE * seconds:
            return None
        if middle:
            return statistics.median(
                100.0 * (1.0 - carried / total)
                for _, total, carried in samples)
        total = sum(sample[1] for sample in samples)
        carried = sum(sample[2] for sample in samples)
        return 100.0 * (1.0 - carried / total)

    def step(self, readings, mono_now):
        """Take this pass's readings and return the fields to publish."""
        spec = self.spec
        bank, bank_at = self.reading(readings, spec["bank"])
        pack, pack_at = self.reading(readings, spec["pack"])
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
        out["pair_share_pct"] = 100.0 * (1.0 - carried / total)
        quiet = self._stretch(mono_now, spec["quiet_for"])
        back = self._stretch(mono_now, spec["back_for"], middle=True)
        if quiet is not None and quiet < spec["quiet_below_pct"]:
            self.quiet = True
        elif back is not None and back >= spec["back_above_pct"]:
            self.quiet = False
        return self._with_flag(out)

    def _with_flag(self, out):
        if self.quiet is not None:
            out["pair_quiet"] = 1.0 if self.quiet else 0.0
        return out

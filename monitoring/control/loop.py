"""The service: everything ambient on one side, the decision on the other.

This is the only module that reads a clock, touches a file or drives a pin.
It gathers, calls `decide`, applies what came back, and publishes what it
did. The judgment lives in `decide`, which is pure, so the awkward parts are
testable without waiting for real time to pass or owning a relay.

What it will not do
-------------------
**It does not drive a relay to a state that only a reading can justify.**
Starting up, the loop touches nothing until it has something to act on. Every
load's de-energized state is its fail-safe, which is the state the machine
already sits in while the controller is not running, so acting ahead of
information buys nothing and costs a recorder cycle on every restart. A shed
that rests on no reading is carried out at once: an operator's force off, the
recorder's follow rule, and a latch kept from before the restart. The first
pass with a reading in hand acts on everything else, once.

**It does not advance the clock's high-water mark from an untrusted clock.**
One fast wrong reading recorded there would be a bound no real clock could
ever clear.

**It does not let a failure to publish stop it controlling.** Publishing is
how somebody finds out what happened; controlling is the job.

**It does not start without a boot identity.** Every stamp the loop keeps is
on the monotonic clock, which restarts at zero each boot, so the identity is
what makes a stored stamp comparable with a current one. Without it the state
file is discarded on every read, the tier ratchet silently stops existing,
and a tier would release the moment the battery rose a point. That is a
degradation nobody would notice from the data, so it refuses instead.
"""

import datetime
import json
import math
import os
import sys

from . import (absorption, alerts, balance, clock, decide, estimate, files,
               guard, levels, meter, override, pairwatch, relay, resync,
               runway, spec, sun)


class LoopError(RuntimeError):
    """The loop cannot run, and will not pretend to."""


#: What the loop records about a pin, apart from what decided it.
PIN_RECORD = ("level", "applied", "level_changes")


class Loop:
    """One node's control loop.

    Everything it needs from the world is injected, so a test can run a
    thousand passes against a fake clock and a recording relay. The defaults
    are what the service uses.
    """

    def __init__(self, node, location, zone, relays=None, now=None,
                 monotonic=None, trust=None, readings=None, switches=None,
                 state_path=None, high_water_path=None, latch_path=None,
                 publish=None,
                 published_path=None, boot=None, prune=None, drop=None,
                 restore_shedding=None, balance_path=None, end_push=None):
        self.node = node
        self.specs = spec.load_control(node)

        self._boot = files.boot_id() if boot is None else boot
        if not self._boot:
            raise LoopError(
                "cannot read a boot identity, so a stored monotonic stamp "
                "cannot be told from one belonging to a previous boot. The "
                "tier ratchet depends on it, and without it every tier would "
                "release as soon as the battery rose a point")
        self.location = location
        self.zone = zone

        self._relays = relays if relays is not None else {
            output: relay.Relay(pin, polarity, load["trigger"])
            for load in self.specs.values()
            for output, pin, polarity in spec.outputs(load)}

        self._now = now or (lambda: datetime.datetime.now(self.zone))
        self._monotonic = monotonic or files.monotonic
        self._trust = trust or clock.assess
        self._readings = readings or files.read_readings
        self._switches = switches or files.read_switches
        self._state_path = state_path
        self._published_path = published_path
        self._high_water_path = high_water_path
        self._latch_path = latch_path
        self._publish = publish if publish is not None else files.write_json
        self._prune = prune or override.prune_expired
        self._drop = drop or override.clear_if_unchanged
        self._restore_shedding = restore_shedding or (
            lambda: override.set_shedding(True))
        self._drop_failing = False
        self._keep_failing = set()
        # The overrides that end when the bank reads full, as stored while it
        # did, and not yet removed.
        self._full_pending = {}

        self.state = files.read_state(self._state_path,
                                      this_boot=self._boot)
        # This process has driven nothing, and the last one's pins were released
        # when it ended, so nothing commanded on before this moment is running.
        for held in self.state.values():
            if isinstance(held, dict) and held.get("commanded") is True:
                held["restarted"] = True
        self._latches_saved = self._restore_latches()
        # What an irrigation load keeps across a reboot: the day's amp-hours,
        # its failed starts, its lockout, the last day it watered. The state
        # file above is in tmpfs and gone after a reboot, so this comes back
        # from the card when the state does not have it.
        self._persisted = {}
        for name, load in self.specs.items():
            if load["type"] != "sequenced_ac":
                continue
            held = self.state.setdefault(name, {})
            if not isinstance(held.get("persist"), dict) or held.get(
                    "record_unreadable"):
                self._read_record(name)
            self._persisted[name] = held.get("persist")
        # What each load draws, measured as the loop switches it. Its
        # figures come back from the card, where a test made once is kept.
        metered = spec.load_meter(node, self.specs or {})
        self._meter = None if metered is None else meter.Meter(
            metered, self.specs, files.read_json(metered["state_file"]))
        self._meter_failing = False
        # Whether the shunt's count is due a reset to 100%. It only reports.
        resyncing = spec.load_resync(node)
        self._resync = None if resyncing is None else resync.Resync(resyncing)
        self._resync_failing = False
        self._resync_fields = {}
        # What the days of sun ahead leave in the bank at each shed level.
        # It only reports.
        self._runway = spec.load_runway(node)
        self._runway_fields = {}
        self._runway_failing = False
        # The last request to lower the shunt's count: when, on the
        # monotonic clock, and as (percent, epoch) for publishing.
        self._clamp_mono = {}
        self._clamp_asked = None
        self._clamp_reason = None
        self._clamp_failing = False
        # What a day as long as today's would use at each shed level, from
        # the meter's figures. Worked out again when the day or the figures
        # change, and on every pass after a failure.
        self._estimate_fields = {}
        self._estimate_key = None
        self._estimate_failing = False
        # What overrides the charge allows. Without one nothing is blocked.
        guarding = spec.load_guard(node)
        self._guard = None if guarding is None else guard.Guard(guarding)
        if self._guard is not None:
            self._guard.restore(self.state.get("_guard"))
            if "_guard" not in self.state:
                # No record from this boot, so the hour since the last brief
                # override cannot be told. It counts from the start.
                self._guard.assume_recent_brief()
        self._guard_fields = {}
        self._guard_failing = False
        self._charge_known = True
        # When the monitored pack last reached top balance, and the push that
        # holds load back until it does. The last balance comes back from
        # the card. A hold under way comes back from the state, within one
        # boot only, since its stamps are on the monotonic clock.
        balancing = (spec.load_balance(node, self.specs)
                     if self.specs else None)
        self._balance_path = balance_path
        self._end_push = end_push or override.end_push_if_unchanged
        self._balance = None
        self._balance_saved = None
        if balancing is not None:
            if balance_path:
                self._balance_saved = files.read_balance(balance_path)[
                    "last_balance_time"]
            self._balance = balance.Tracker(balancing, self._balance_saved)
            self._balance.restore(self.state.get("_balance"))
        self._balance_fields = {}
        self._balance_failing = False
        self._push_status_failing = False
        self._push_failing = False
        # A stored push this pass found ended, to take out of the file, and
        # whether top balance ended it.
        self._push_ended = None
        self._push_reached = False
        # The stored push a standing hold has recorded a balance for, so it
        # is recorded once for each push.
        self._renewed_for = None
        # The charger's absorption time manager. The target, when it last
        # changed and the last request id come back from the card. The
        # stamp is on the monotonic clock, so it comes back only within one
        # boot.
        self._absorption = (spec.load_absorption(node, self.specs)
                            if self.specs else None)
        self._absorption_state = None
        self._absorption_saved = None
        if self._absorption is not None:
            self._absorption_state = absorption.read_state(
                self._absorption["state_file"], self._boot)
            self._absorption_saved = dict(self._absorption_state)
        # The watch on the packs that have no meter of their own.
        watching = spec.load_pair_watch(node)
        self._pair = None if watching is None else pairwatch.Watch(watching)
        self._pair_fields = {}
        self._pair_failing = False
        # Phone alerts on flags the loop publishes.
        telling = spec.load_alerts(node)
        self._alerts = None if telling is None else alerts.Alerts(telling)
        self._alerts_failing = False
        self._absorption_fields = {}
        self._absorption_failing = False
        self._absorption_request_failing = False
        self._absorption_withdraw_failing = False
        # When this process first found the clock untrusted, on the monotonic
        # clock, or None while it is trusted. A push is not held for longer
        # than its longest by a clock that stays untrusted.
        self._untrusted_since = None
        # A stored push whose start a trusted clock was found behind, and
        # the wall time it was first found so, as (push, wall).
        self._ahead = None
        self.started = self._monotonic()
        self.passes = 0
        #: The level this process has driven on each pin. Not the stored
        #: level: the line is released when a process ends, so a pin this
        #: process has not yet driven is de-energized whatever the state says.
        self._driven = {}

    # -- the sun ------------------------------------------------------------

    def _suns(self, local_now):
        """Today's events and its neighbours'.

        A window is an offset from an event, so one reaching far enough past
        sunset belongs partly to the next calendar day, and the hour after
        midnight falls inside a window anchored on yesterday.
        """
        today = local_now.date()
        out = []
        for offset in (-1, 0, 1):
            day = today + datetime.timedelta(days=offset)
            rise, _, set_ = sun.events(day, self.location["latitude"],
                                       self.location["longitude"], self.zone)
            out.append({"sunrise": rise, "sunset": set_})
        return out

    # -- one pass -----------------------------------------------------------

    def once(self, apply=True, persist=True):
        """Gather, decide, apply, publish. Returns the decisions.

        `persist` false leaves no trace: no state file, no published
        document, no advance of the clock's high-water mark. A dry run has
        to be that, or looking at a machine changes it. The published
        document is what the controller reports to the database, so a dry
        run writing it would replace a live load's status with a decision
        that was never carried out, and somebody reading a dashboard would
        see a shed that never happened.
        """
        local_now = self._now()
        mono_now = self._monotonic()

        held = files.read_high_water(self._high_water_path)
        verdict = self._trust(high_water=held)
        if verdict.trusted and persist:
            # Only from a clock that was trusted when it was read.
            self._keep("the clock's high-water mark", files.note_high_water,
                       local_now.timestamp(), self._high_water_path)

        try:
            # Skipped on an untrusted clock, and the decision would come out
            # the same either way, since a schedule is not applied without a
            # clock to place it against. Two smaller reasons to keep it: there
            # is no point doing astronomy nobody will read, and a failure
            # inside it would replace the real reason the clock is distrusted
            # with a complaint about the sun.
            suns = self._suns(local_now) if verdict.trusted else []
        except sun.NoSunEvent:
            # Impossible at these latitudes, and a schedule that cannot be
            # placed is a schedule that must not be applied.
            suns, verdict = [], clock.Trust(
                False, "the sun does not rise or set here on this date")

        for name in self._persisted:
            if (self.state.get(name) or {}).get("record_unreadable"):
                self._read_record(name)

        prior = self.state
        switches = self._switches()
        readings = self._readings()
        blocked = self._watch_guard(readings, switches, mono_now,
                                    local_now.timestamp(), verdict.trusted)
        push = self._watch_balance(readings, switches, mono_now, local_now,
                                   verdict)
        shedding_forced_on = blocked and not switches["shedding_enabled"]
        decisions, self.state = decide.decide(
            local_now, mono_now, verdict.trusted,
            readings, switches, self.specs, self.state, suns, blocked=blocked,
            longest=None if self._guard is None
            else self._guard.spec["max_duration"],
            longest_shed=None if self._guard is None
            else self._guard.spec["max_shed_duration"],
            charge_known=self._charge_known, push=push)
        if self._guard is not None:
            self.state["_guard"] = self._guard.snapshot()
        if self._balance is not None:
            self.state["_balance"] = self._balance.snapshot()
        if persist:
            self._drop_ignored(switches, shedding_forced_on,
                               local_now.timestamp(), verdict.trusted)

        if apply:
            driven = []
            try:
                self._apply(decisions, driven)
            except BaseException:
                if persist:
                    self._save_pins(prior, driven)
                raise
            if persist and self._meter is not None:
                self._measure(decisions, driven, readings, local_now,
                              mono_now, verdict, suns)

        self.passes += 1
        if persist and self._resync is not None:
            self._watch_resync(readings, mono_now, local_now, verdict)
        if persist and self._meter is not None:
            self._watch_estimate(local_now, suns)
        if persist and self._runway is not None:
            self._watch_runway(readings, local_now, suns)
        if persist and self._absorption is not None:
            self._watch_absorption(readings, mono_now, verdict)
        if persist and self._pair is not None:
            self._watch_pair(readings, mono_now)
        if persist:
            # The last top balance goes to the card before the state that
            # says its hold completed. See Tracker.restore.
            self._save_balance()
            self._keep("the loop state", files.write_state, self.state,
                       self._state_path, boot=self._boot)
            self._save_persisted()
            self._save_latches()
            self._end_stored_push(switches)
            self._publish_state(decisions, local_now, mono_now, verdict)
            if verdict.trusted:
                self._prune_expired(switches, local_now.timestamp())
        return decisions

    def _measure(self, decisions, driven, readings, local_now, mono_now,
                 verdict, suns):
        """Give the meter this pass, and keep its figures on the card.

        A failure to measure or to write is reported and otherwise ignored:
        controlling is the job.
        """
        try:
            self._meter.observe(
                mono_now, local_now.timestamp() if verdict.trusted else None,
                local_now, suns, readings,
                {name: decisions[name].connected for name in driven})
            if self._meter.changed:
                files.write_json(self._meter.spec["state_file"],
                                 self._meter.results, mode=0o644,
                                 durable=True)
                self._meter.changed = False
            self._meter_failing = False
        except Exception as exc:
            # Once per run of failures: a card that will not take the write
            # fails on every pass.
            if not self._meter_failing:
                sys.stderr.write("load meter: %s\n" % exc)
            self._meter_failing = True

    def _asked_brief(self, switches, now_epoch, trusted):
        """Whether an override that adds load is stored marked as a brief
        one, and not yet expired."""
        for entry in switches["loads"].values():
            if (not isinstance(entry, dict) or entry.get("brief") is not True
                    or entry.get("force") not in ("on", "level")
                    or entry.get("bound") == "at_most"):
                continue
            expires = entry.get("expires_epoch")
            if (isinstance(expires, bool)
                    or not isinstance(expires, (int, float))
                    or (trusted and now_epoch >= expires)):
                continue
            return True
        return False

    def _watch_guard(self, readings, switches, mono_now, now_epoch, trusted):
        """Whether the charge forbids an override that adds load on this
        pass. A failure blocks them, since a guard that cannot tell must not
        let one through, and is reported once; controlling goes on."""
        # A guard that fails counts as one that read the charge low.
        self._charge_known = True
        if self._guard is None:
            return False
        try:
            asked = self._asked_brief(switches, now_epoch, trusted)
            self._guard.observe(mono_now, readings, asked)
            self._guard_fields = self._guard.fields(mono_now)
            self._guard_failing = False
            self._charge_known = self._guard.known
            return self._guard.blocked(mono_now)
        except Exception as exc:
            self._charge_known = True
            self._guard_fields = {}
            if not self._guard_failing:
                sys.stderr.write("low-battery guard: %s\n" % exc)
            self._guard_failing = True
            return True

    def _watch_balance(self, readings, switches, mono_now, local_now,
                       verdict):
        """Give the top balance tracker this pass, and work out where a
        stored push stands. Returns the push's limits for the decision while
        it runs, or None.

        A failure of the tracker is reported once, and its hold starts
        again. A failure to work out the push leaves no push in force: it
        only ever reduces load, so dropping it adds no risk the rules
        without it do not already take.

        A completed hold that still stands ends a running push: the cells
        are at top balance, so the time is recorded again. That covers a
        push started after the hold completed, and a clock that stepped back
        between the start and the hold.
        """
        self._balance_fields = {}
        self._push_ended = None
        self._push_reached = False
        trusted = verdict.trusted
        if trusted:
            self._untrusted_since = None
        elif self._untrusted_since is None:
            self._untrusted_since = mono_now
        if self._balance is None:
            return None
        tracker = self._balance
        now = local_now.timestamp()
        wall = now if trusted else None
        try:
            tracker.observe(mono_now, wall, readings)
            observed = True
        except Exception as exc:
            observed = False
            self._tracker_failed(exc)
        limits, pushed = self._work_out_push(switches, mono_now, now,
                                             trusted)
        if observed:
            # Read once the push is worked out, since ending one can record
            # a balance.
            try:
                self._balance_fields = tracker.fields(wall)
                self._balance_failing = False
            except Exception as exc:
                self._tracker_failed(exc)
        self._balance_fields.update(pushed)
        return limits

    def _tracker_failed(self, exc):
        """Forget the hold, and report the failure once."""
        self._balance.lost()
        if not self._balance_failing:
            sys.stderr.write("top balance: %s\n" % exc)
        self._balance_failing = True

    def _work_out_push(self, switches, mono_now, now, trusted):
        """Where the stored push stands. Returns its limits for the
        decision while it runs, or None, and its published fields."""
        tracker = self._balance
        try:
            pushing = tracker.spec["push"]
            stored = switches.get("balance_push")
            if pushing is None:
                # Nothing on this node can be held back, so a stored push
                # does nothing, and is taken out on a trusted clock.
                state, end = balance.NONE, None
                if stored is not None and trusted:
                    self._push_ended = stored
            else:
                untrusted_for = (None if trusted
                                 else mono_now - self._untrusted_since)
                placed = balance.push_entry(stored)
                if (trusted and placed is not None
                        and now < placed["started_epoch"]
                        and (self._ahead is None
                             or self._ahead[0] != stored)):
                    # The clock stepped back past the start.
                    self._ahead = (stored, now)
                since = (self._ahead[1] if self._ahead is not None
                         and self._ahead[0] == stored else None)
                state, end = balance.push_status(
                    stored, tracker.last, now, trusted, pushing["longest"],
                    untrusted_for=untrusted_for, since=since)
                if state == balance.RUNNING and tracker.standing and trusted:
                    if self._renewed_for != stored:
                        tracker.renew(now)
                        self._renewed_for = stored
                    state = balance.REACHED
                if state in (balance.EXPIRED, balance.REACHED):
                    self._push_ended = stored
                    self._push_reached = state == balance.REACHED
            fields = balance.push_fields(state, end, now, trusted)
            self._push_status_failing = False
            if state == balance.RUNNING:
                return balance.push_limits(pushing, end), fields
            return None, fields
        except Exception as exc:
            if not self._push_status_failing:
                sys.stderr.write("push to top balance: %s\n" % exc)
            self._push_status_failing = True
            return None, {}

    def _save_balance(self):
        """Write the last top balance to the card when it differs from what
        is there. A balance is reached twice a month or so, so the card is
        not worn by it."""
        if self._balance is None or not self._balance_path:
            return
        last = self._balance.last
        if last is None or last == self._balance_saved:
            return
        try:
            files.write_balance(last, self._balance_path)
        except OSError as exc:
            if "the last top balance" not in self._keep_failing:
                sys.stderr.write("could not write the last top balance: %s\n"
                                 % exc)
            self._keep_failing.add("the last top balance")
        else:
            self._keep_failing.discard("the last top balance")
            self._balance_saved = last

    def _end_stored_push(self, switches):
        """Take an ended push out of the switches file, so the page and the
        command line stop showing it.

        A push ended by top balance is taken out only once that balance is
        on the card. Until then the stored push is what a restart would use
        to know a push was asked for. Each attempt is made only if the file
        still holds the push this pass read, so a push started again in
        between is kept. A failure is reported once, and tried again on the
        next pass, which finds the push ended again.
        """
        ended = self._push_ended
        if ended is None:
            return
        if (self._push_reached and self._balance_path
                and self._balance_saved != self._balance.last):
            return
        try:
            if self._end_push(ended) is False:
                raise OSError("the switches file cannot be read")
            self._push_failing = False
        except OSError as exc:
            if not self._push_failing:
                sys.stderr.write("could not end the push to top balance: "
                                 "%s\n" % exc)
            self._push_failing = True

    def _bank_full(self):
        """Whether the reset check has seen the bank full for its whole
        hold."""
        if self._resync is None:
            return False
        seconds = self._resync_fields.get("resync_full_seconds")
        return seconds is not None and seconds >= self._resync.spec["hold"]

    def _drop_ignored(self, switches, shedding_forced_on, now_epoch=None,
                      trusted=False):
        """Take out of the switches file the overrides the guard dropped, so
        they do not bind again when the battery recovers, and those asked to
        last until the bank reads full once it does.

        An override is removed only when the guard has a fresh charge under
        its limit: with no reading it is ignored and kept. Each is removed
        only if the file still holds what this pass read, so a change made
        in between is not lost.
        """
        seen = {}
        low = self._guard is not None and self._guard.low
        if low:
            for held in self.state.values():
                if isinstance(held, dict):
                    for name in held.get("override_ignored") or ():
                        if name in switches["loads"]:
                            seen[name] = switches["loads"][name]
        if self._guard is not None and trusted:
            # An override that ends further off than the longest allowed is
            # never read, and is taken out so it cannot bind later as its
            # end comes within reach.
            longest = self._guard.spec["max_duration"]
            longest_shed = self._guard.spec["max_shed_duration"]
            for name, entry in switches["loads"].items():
                if decide.too_long(entry, now_epoch, longest, longest_shed):
                    seen[name] = entry
        if self._bank_full():
            # The entries stored while the bank reads full are the ones to
            # remove, and they stay pending until the write succeeds. One
            # stored after the bank leaves full is not among them.
            for name, entry in switches["loads"].items():
                if isinstance(entry, dict) and entry.get("until_full") is True:
                    self._full_pending[name] = entry
        seen.update(self._full_pending)
        if not seen and not (shedding_forced_on and low):
            return
        try:
            if seen and self._drop(seen) is False:
                raise OSError("the switches file cannot be read")
            if shedding_forced_on and low:
                self._restore_shedding()
            self._drop_failing = False
            self._full_pending = {}
        except OSError as exc:
            if not self._drop_failing:
                sys.stderr.write("could not write the switches file: %s\n"
                                 % exc)
            self._drop_failing = True

    def _restore_latches(self):
        """Bring back the latches a reboot took from the state in tmpfs.

        Only into a load that has none in the state, so a restart within a
        boot keeps what the state holds. Returns what is on the card, in the
        form the next save compares against.
        """
        if not self._latch_path:
            return {}
        saved = files.read_latches(self._latch_path)
        for name, load in self.specs.items():
            record = saved.get(name)
            if "shed_ladder" not in load or not isinstance(record, dict):
                continue
            held = self.state.setdefault(name, {})
            if "latched" in held or "floor_latched" in held:
                continue
            tiers = record.get("latched")
            steps = len(load["shed_ladder"]["tiers"])
            if isinstance(tiers, dict):
                # Only the steps the ladder has: a latch for a step that
                # was taken out of the node file could never be cleared.
                held["latched"] = {
                    str(key): True for key, value in tiers.items()
                    if value is True and str(key).isdecimal()
                    and int(key) < steps and str(int(key)) == str(key)}
            owner = record.get("floor_latched_by")
            if record.get("floor_latched") is True and isinstance(owner, str):
                held["floor_latched"] = True
                held["floor_latched_by"] = owner
        return saved

    def _save_latches(self):
        """Write the latches to the card when they differ from what is
        there. A change is rare, so the card is not worn by it."""
        if not self._latch_path:
            return
        now = {}
        for name, held in self.state.items():
            if not isinstance(held, dict):
                continue
            tiers = {key: True for key, value
                     in (held.get("latched") or {}).items() if value is True}
            floor = held.get("floor_latched") is True
            if tiers or floor:
                now[name] = {"latched": tiers, "floor_latched": floor,
                             "floor_latched_by": (held.get("floor_latched_by")
                                                  if floor else None)}
        if now == self._latches_saved:
            return
        try:
            files.write_latches(now, self._latch_path)
        except OSError as exc:
            if "the latches" not in self._keep_failing:
                sys.stderr.write("could not write the latches: %s\n" % exc)
            self._keep_failing.add("the latches")
        else:
            self._keep_failing.discard("the latches")
            self._latches_saved = now

    def _keep(self, what, write, *args, **kwargs):
        """Run a write to disk that controlling does not depend on.

        A full or read-only card must not stop the pass: every relay would
        then stay at its fail-safe and nothing would enforce the floor. The
        failure is reported once while it lasts and again after it clears.
        """
        try:
            write(*args, **kwargs)
        except OSError as exc:
            if what not in self._keep_failing:
                sys.stderr.write("could not write %s: %s\n" % (what, exc))
            self._keep_failing.add(what)
        else:
            self._keep_failing.discard(what)

    def _watch_resync(self, readings, mono_now, local_now, verdict):
        """Give the reset detector this pass. A failure is reported and
        otherwise ignored: controlling is the job."""
        try:
            self._resync.observe(
                mono_now, local_now.timestamp() if verdict.trusted else None,
                readings)
            self._resync_fields = self._resync.fields(mono_now)
            self._resync_fields.update(self._clamp(local_now, mono_now,
                                                   verdict))
            self._resync_failing = False
        except Exception as exc:
            # The hold has not seen this pass, so it starts again.
            self._resync.lost()
            self._resync_fields = {}
            if not self._resync_failing:
                sys.stderr.write("shunt reset check: %s\n" % exc)
            self._resync_failing = True

    def _clamp(self, local_now, mono_now, verdict):
        """Ask the shunt's collector to change the shunt's count, when the
        bank's readings say it is wrong, and withdraw the request when they
        stop saying so.

        The controller touches no device. It leaves a request file, and the
        collector, which owns the shunt, carries it out under rules of its
        own: at most one write of each kind in twenty hours, on a request
        under ten minutes old. Two things can be asked for. A sync sets the
        count to 100% once the bank has read full for the whole hold and the
        shunt reads lower. A clamp lowers the count to the whole percent
        under the ceiling when the shunt has read above it for the whole
        hold. A sync wins when both hold. One request is waiting at a time,
        a request is withdrawn when its reason has gone, and another is not
        left until the retry time has passed. A request that cannot be left
        is reported once and does not touch the reset check. Returns the
        fields to publish.
        """
        sync = self._resync.spec.get("sync")
        clamp = self._resync.spec.get("clamp")
        block = sync or clamp
        if block is None:
            return {}
        fields = {}
        if self._clamp_asked is not None:
            fields["resync_clamp_percent"] = float(self._clamp_asked[0])
            fields["resync_clamp_requested_at"] = float(self._clamp_asked[1])
        ceiling = self._resync.ceiling
        wanted = None
        if sync is not None and self._resync.due:
            wanted = ("sync", 100, sync)
        elif (clamp is not None and self._resync.over
                and ceiling is not None):
            wanted = ("ceiling", int(math.floor(ceiling)), clamp)
        waiting = os.path.exists(block["request_file"])
        if wanted is None:
            if waiting:
                self._remove_request(block["request_file"])
            return fields
        reason, percent, ask = wanted
        if waiting and self._clamp_reason != reason:
            # A request for something else, or one left before a restart,
            # does not stand in for this one.
            self._remove_request(block["request_file"])
            waiting = False
        # The retry time is kept per reason: a sync is not held back by the
        # time since a clamp request.
        last = self._clamp_mono.get(reason)
        if (waiting or not verdict.trusted
                or (last is not None and mono_now - last < ask["retry"])):
            return fields
        if reason != "sync" and not 1 <= percent <= 99:
            return fields
        now = local_now.timestamp()
        try:
            files.write_json(block["request_file"], {
                "percent": percent, "requested_at": now,
                "reason": reason}, mode=0o644)
        except OSError as exc:
            if not self._clamp_failing:
                sys.stderr.write("shunt count request: %s\n" % exc)
            self._clamp_failing = True
            return fields
        self._clamp_failing = False
        self._clamp_mono[reason] = mono_now
        self._clamp_asked = (percent, now)
        self._clamp_reason = reason
        fields["resync_clamp_percent"] = float(percent)
        fields["resync_clamp_requested_at"] = float(now)
        return fields

    @staticmethod
    def _remove_request(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _watch_estimate(self, local_now, suns):
        """Work out a day's amp-hours at each shed level when the day or the
        meter's figures have changed. A failure is reported and otherwise
        ignored: controlling is the job.

        Nothing is published without a trusted clock: it is what places the
        sun, so there are no sun events without one.
        """
        try:
            key = (str(local_now.date()) if suns else None,
                   json.dumps(self._meter.results, sort_keys=True))
            if key == self._estimate_key:
                return
            self._estimate_key = key
            self._estimate_fields = {}
            self._estimate_fields = estimate.day_estimate(
                self._meter.results, self.specs, local_now, suns,
                levels.describe, self._meter.spec["wired_around"],
                self._undriven_branches(),
                None if self._balance is None
                else self._balance.spec["push"])
            self._estimate_failing = False
        except Exception as exc:
            self._estimate_key = None
            self._estimate_fields = {}
            if not self._estimate_failing:
                sys.stderr.write("day estimate: %s\n" % exc)
            self._estimate_failing = True

    def _watch_runway(self, readings, local_now, suns):
        """Work out the charge each shed level leaves through the days of sun
        ahead. A failure is reported and otherwise ignored: controlling is
        the job. With nothing honest to say, only `runway_ok` is published,
        as 0."""
        try:
            self._runway_fields = self._runway_plan(readings, local_now, suns)
            self._runway_failing = False
        except Exception as exc:
            self._runway_fields = {"runway_ok": 0.0}
            if not self._runway_failing:
                sys.stderr.write("runway: %s\n" % exc)
            self._runway_failing = True

    def _runway_plan(self, readings, local_now, suns):
        none = {"runway_ok": 0.0}
        block = self._runway
        if not suns:
            return none
        forecast = readings.get(block["forecast"]) or {}
        fields = forecast.get("fields") or {}
        midnight = local_now.replace(hour=0, minute=0, second=0,
                                     microsecond=0).timestamp()
        if (not forecast.get("age_seconds", float("inf"))
                <= block["stale_after"]
                or abs((fields.get("today_epoch") or 0.0) - midnight) > 1.0):
            return none
        charge = None
        for key in spec.RUNWAY_SOURCES:
            source = block["sources"].get(key)
            if source is None:
                continue
            reading = readings.get(source["device"]) or {}
            value = (reading.get("fields") or {}).get(source["field"])
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and 0.0 <= value <= 100.0
                    and reading.get("age_seconds", float("inf"))
                    <= block["charge_stale_after"]):
                charge = float(value)
                break
        if charge is None:
            return none
        today = suns[len(suns) // 2]
        return runway.plan(block, charge, fields, self._estimate_fields,
                           local_now, today["sunrise"], today["sunset"]
                           ) or none

    def _watch_pair(self, readings, mono_now):
        """Give the watch on the unmetered packs this pass. A failure is
        reported once and otherwise ignored: controlling is the job."""
        try:
            self._pair_fields = self._pair.step(readings, mono_now)
            self._pair_failing = False
        except Exception as exc:
            self._pair_fields = {}
            if not self._pair_failing:
                sys.stderr.write("pair watch: %s\n" % exc)
            self._pair_failing = True

    def _watch_alerts(self, fields, mono_now):
        """Give the phone alerts this pass's flags. A failure is reported
        once and otherwise ignored: controlling is the job."""
        try:
            self._alerts.step(fields, mono_now)
            self._alerts_failing = False
        except Exception as exc:
            if not self._alerts_failing:
                sys.stderr.write("alerts: %s\n" % exc)
            self._alerts_failing = True

    def _watch_absorption(self, readings, mono_now, verdict):
        """Give the charger's absorption time manager this pass. A failure
        is reported once and otherwise ignored: controlling is the job.

        The pass reads the off switch, the charger's reading, the state of
        charge the ladders read, whether a top balance is due as the tracker
        gave it on this pass, and the request that stands. absorption.step
        says what to do. The controller touches no device: it leaves a
        request for the charger's collector, which carries it out under
        rules of its own.
        """
        try:
            self._absorption_fields = self._absorption_pass(
                self._absorption, readings, mono_now, verdict)
            self._absorption_failing = False
        except Exception as exc:
            self._absorption_fields = {
                "absorption_reason": absorption.REASON_FAILED}
            if not self._absorption_failing:
                sys.stderr.write("absorption time: %s\n" % exc)
            self._absorption_failing = True

    def _absorption_pass(self, block, readings, mono_now, verdict):
        state = self._absorption_state
        enabled = absorption.read_enabled(block["switch_file"])
        if not enabled:
            self._withdraw_absorption_request(block)
        charger = absorption.charger_reading(readings, block["charger"])
        due = self._balance_fields.get("balance_due")
        # A push to top balance that runs asks for the long time too, with
        # no top balance due yet.
        pushing = (self._balance_fields.get("push_active") or 0.0) > 0.5
        standing = absorption.standing_request(block["request_file"],
                                               self._boot, mono_now)
        failed = absorption.failed_request(charger, standing)
        taken = absorption.step(
            absorption.soc_reading(readings, block["source"],
                                   block["stale_after"]),
            None if due is None else due > 0.5, mono_now, state["changed"],
            state["target"], block["settings"], enabled=enabled,
            trusted=verdict.trusted, charger=charger, standing=standing,
            pushing=pushing,
            wait=absorption.resend_wait(state["backoff"], failed))
        if taken.write:
            taken, enabled, standing = self._absorption_request(
                block, taken, charger, standing, mono_now, failed)
        elif taken.change:
            # The first target, which the charger already holds: kept, and
            # its hold starts, with no request.
            state.update(target=taken.target, changed=mono_now, backoff=0)
        self._save_absorption(block)
        return absorption.fields_for(taken, enabled, charger, standing)

    def _withdraw_absorption_request(self, block):
        """Take away a request left on the card while the manager is off,
        on every such pass, the clock and the readings aside. A removal that
        fails is reported once, and the next pass tries again."""
        try:
            absorption.clear_request_if_off(block["request_file"],
                                            block["switch_file"])
        except OSError as exc:
            if not self._absorption_withdraw_failing:
                sys.stderr.write("could not withdraw the absorption time "
                                 "request while the manager is off: %s\n"
                                 % exc)
            self._absorption_withdraw_failing = True
        else:
            self._absorption_withdraw_failing = False

    def _absorption_request(self, block, taken, charger, standing, mono_now,
                            failed):
        """Leave the request a pass asked for. Returns the pass as it came
        out: what was decided, whether the manager is on, and the request
        that stands.

        The id is one above every id the controller, the request file, the
        collector's record and the charger's reading know, so ids rise
        across a restart too. The request is left with
        write_request_unless_off, so it never outlives the off switch. A
        changed target is kept only once its request stands. So a switch
        turned off during the pass, or a request that cannot be written,
        changes nothing, and the next pass tries again.

        `failed` is whether the collector reports the request that stood
        failed. Another left for the same target then counts one more
        failure in a row, which doubles the wait before the next. A changed
        target, or a request that stood and did not fail, counts none.
        """
        state = self._absorption_state
        number = absorption.id_after(
            state["last_id"], absorption.highest_id(block["request_file"],
                                                    block["record_file"]),
            charger.write_id)
        try:
            stands = absorption.write_request_unless_off(
                block["request_file"], taken.hours, number,
                block["switch_file"], now=mono_now, boot=self._boot)
        except (OSError, ValueError) as exc:
            # A request that reached the card before the error is in the
            # request file, so the next id is above it all the same.
            if not self._absorption_request_failing:
                sys.stderr.write("absorption time request: %s\n" % exc)
            self._absorption_request_failing = True
            return (absorption.kept(state["target"], absorption.REASON_FAILED,
                                    block["settings"]), True, standing)
        self._absorption_request_failing = False
        state["last_id"] = number
        if not stands:
            return (absorption.kept(state["target"],
                                    absorption.REASON_DISABLED,
                                    block["settings"]), False, None)
        if taken.change:
            state["target"] = taken.target
            state["changed"] = mono_now
        state["backoff"] = (min(state["backoff"] + 1, absorption.MAX_BACKOFF)
                            if failed and not taken.change else 0)
        return taken, True, absorption.Standing(
            number, int(round(taken.hours * 100)), 0.0)

    def _save_absorption(self, block):
        """Write the manager's state to the card when it differs from what
        is there. The target changes at most once in six hours and a
        request is left at most about once an hour, so the card is not worn
        by it."""
        state = self._absorption_state
        if state == self._absorption_saved:
            return
        what = "the absorption time state"
        try:
            absorption.write_state(block["state_file"], state, self._boot)
        except OSError as exc:
            if what not in self._keep_failing:
                sys.stderr.write("could not write %s: %s\n" % (what, exc))
            self._keep_failing.add(what)
        else:
            self._keep_failing.discard(what)
            self._absorption_saved = dict(state)

    def _undriven_branches(self):
        """The branches the node file turns off that the wiring leaves
        running: the meter's list of loads nothing drives, kept to the
        direct-current branches, which are the ones the estimate counts."""
        declared = self.node.control.get("loads") or {}
        return [name for name in self._meter.spec["running_undriven"]
                if isinstance(declared.get(name), dict)
                and declared[name].get("type") == "dc_branch"]

    def _prune_expired(self, switches, now_epoch):
        """Take forces past their expiry out of the switches file.

        A force that has expired no longer binds, but left in the file it
        reads on the override page as though it still mattered. Only on a
        trusted clock: while the clock is untrusted a stored force-off still
        binds whatever its expiry says. A failure here is reported and
        otherwise ignored, since controlling is the job.
        """
        if not override.expired(switches, now_epoch):
            return
        try:
            self._prune(now_epoch)
        except OSError as exc:
            sys.stderr.write("could not remove expired forces: %s\n" % exc)

    def _read_record(self, name):
        """Load an irrigation record from the card into the state.

        There and not readable is not the same as never written. Starting
        from nothing would give back the day's limits and any lockout, so a
        record that cannot be read is marked, nothing is written over it, and
        no run starts until it reads again or somebody moves it aside.
        """
        held = self.state.setdefault(name, {})
        path = self.specs[name]["state_file"]
        record = files.read_json(path)
        if record is not None:
            held["persist"] = record
            held.pop("record_unreadable", None)
        elif os.path.exists(path):
            held.pop("persist", None)
            held["record_unreadable"] = True
        else:
            if held.pop("record_unreadable", False):
                # Moved aside: start a fresh one.
                held.pop("persist", None)
        self._persisted[name] = held.get("persist")

    #: The amp-hours an irrigation run may add before its record is written
    #: again. Every other change is written at once. A run then writes a few
    #: times rather than once a shunt reading.
    PERSIST_AMP_HOURS_STEP = 5.0

    def _save_persisted(self):
        for name in self._persisted:
            record = (self.state.get(name) or {}).get("persist")
            if not isinstance(record, dict):
                continue
            last = self._persisted[name] or {}

            def rest(value):
                return {k: v for k, v in value.items()
                        if k != "amp_hours_today"}
            moved = abs(record.get("amp_hours_today", 0.0)
                        - last.get("amp_hours_today", 0.0))
            idle = (self.state.get(name) or {}).get("phase") == "idle"
            held = self.state[name]
            if held.get("record_unreadable"):
                # Never written over: the record there is the only copy of
                # the day's limits.
                held["persist_saved"] = False
                continue
            if rest(record) == rest(last) and (
                    moved < self.PERSIST_AMP_HOURS_STEP
                    and not (idle and moved)):
                held["persist_saved"] = True
                continue
            try:
                files.write_json(self.specs[name]["state_file"], record,
                                 mode=0o644, durable=True)
            except OSError:
                # Controlling goes on. A run does not start on a record that
                # did not reach the card, because after a reboot it would
                # run the same request again.
                held["persist_saved"] = False
                continue
            held["persist_saved"] = True
            self._persisted[name] = dict(record)

    def _apply(self, decisions, driven):
        """Drive each pin, and record the level that actually went out.

        A load that would be connected is not driven until some reading has
        informed a decision about it. Until then the pin is left alone, which
        leaves the load in its de-energized fail-safe, which is the state the
        machine was already in while the controller was not running. Acting
        ahead of information buys nothing and costs a recorder power cycle
        on every start. A shed that rests on no reading is driven at once.

        After the first time a load has been driven, every pass drives it,
        including a pass that is only holding. That is deliberate: within one
        boot the loop's state survives a crash while the pin does not, since
        the line is released when the process dies, so a restarted loop must
        put the load back where it had it rather than wait for fresh news.

        A pin that cannot be driven is fatal rather than logged. The loop
        exists to move relays; one it cannot move is not a degraded service,
        it is a load in an unknown state, and the supervisor restarting the
        process is a better answer than carrying on and publishing numbers
        that describe an intention.

        Each change of the level on the pin is counted, because the minimum
        run and off times exist to limit cycling, which makes cycling the
        thing to watch. Only a level that went out counts: a decision that
        never reached the pin changed nothing about the load. Before this
        process first drives a pin, the pin sits de-energized, so that first
        drive counts exactly when it energizes the relay. If the state says
        an earlier process in this boot left the relay energized, the relay
        dropped when that process let go of the line, and the drop is
        counted too, once. The count lives with the rest of the state, so it
        survives a restart within a boot and starts again from zero with
        each boot.
        """
        for name, decision in decisions.items():
            pin = self._relays.get(name)
            if pin is None:
                continue
            held = self.state.setdefault(name, {})
            informed = (decision.decided_on is not None
                        or self._needs_no_reading(decision))
            if not held.get("applied") and not informed:
                continue
            # Counted only once the drive has gone out, so a pin whose
            # drive fails leaves its record as it was.
            dropped = name not in self._driven and bool(held.get("level"))
            before = self._driven.get(name, False)
            level = pin.apply(decision.connected)
            self._driven[name] = level
            held["level"] = level
            held["applied"] = True
            held["level_changes"] = (int(held.get("level_changes", 0))
                                     + int(dropped) + int(level != before))
            driven.append(name)

    @staticmethod
    def _needs_no_reading(decision):
        """A shed that rests on no battery reading is carried out without
        one: an operator's force off, the recorder's follow rule, and a latch
        kept from before a restart that no reading has yet released.
        Waiting would leave the load running on a normally closed branch
        while the page says it is off."""
        return (not decision.connected
                and decision.reason_code in (decide.OVERRIDE,
                                             decide.AUTO_OFF, decide.FLOOR,
                                             decide.HOLDING_STALE))

    def _save_pins(self, prior, driven):
        """Record the pins a failed pass did drive, and nothing else of it.

        A pin that cannot be driven ends the process, and ending it releases
        every line it held. The pins driven before the fault did move, so the
        next process has to read where they were left. The rest of the pass
        is not kept: a load the fault stopped short of was commanded and
        never driven, and keeping that command would start its timers on a
        change that never happened. The next process decides again from the
        state before this pass.
        """
        state = {name: dict(load) for name, load in prior.items()}
        for name in driven:
            held = self.state[name]
            state.setdefault(name, {}).update(
                {key: held[key] for key in PIN_RECORD})
        try:
            files.write_state(state, self._state_path, boot=self._boot)
        except Exception:
            # The fault that ended the pass is the one to report.
            pass

    # -- what it tells the world -------------------------------------------

    def _publish_state(self, decisions, local_now, mono_now, verdict):
        """Write what this pass decided, for the reporting driver to read.

        The loop's own fields sit under `fields` and each load's under
        `loads`, by name, with the field names bare. The reader turns each
        load into its own point tagged with the load, so a chart repeats
        over loads without naming any and a load added to the node file
        needs no panel edited. The meter's figures sit under `figures`, by
        output, for every output with one kept, driven or not.

        `decided_on` is left out, not written as zero, when no value
        informed the decision: a zero would read as a battery at zero
        percent. `floor_latched_by` is left out the same way while nothing
        holds the floor: a blank would be a value naming no source.
        """
        fields = {
            "clock_synced": 1.0 if verdict.trusted else 0.0,
            "clock_reason": verdict.reason,
            "passes": float(self.passes),
            "loop_monotonic": float(mono_now),
        }
        loads = {}
        for name, decision in decisions.items():
            held = self.state.get(name, {})
            load = {
                "powered": 1.0 if decision.connected else 0.0,
                "level": 1.0 if held.get("level") else 0.0,
                "shed_level": float(decision.tier),
                "reason_code": float(decision.reason_code),
                "reason": decision.reason,
                "schedule_suspended": 1.0 if (
                    decision.reason_code == decide.SCHEDULE_SUSPENDED) else 0.0,
                "floor_latched": 1.0 if held.get("floor_latched") else 0.0,
                "level_changes": float(held.get("level_changes", 0)),
            }
            if decision.decided_on is not None:
                load["decided_on"] = float(decision.decided_on)
            if held.get("floor_latched") and held.get("floor_latched_by"):
                load["floor_latched_by"] = str(held["floor_latched_by"])
            # Fields a load type adds of its own, such as an irrigation
            # load's amp-hours today.
            for key, value in (held.get("published_extra") or {}).items():
                load[key] = float(value)
            loads[name] = load
        document = {"fields": fields, "loads": loads,
                    "monotonic": float(mono_now), "boot_id": self._boot}
        fields.update(self._resync_fields)
        fields.update(self._guard_fields)
        fields.update(self._estimate_fields)
        fields.update(self._runway_fields)
        fields.update(self._balance_fields)
        fields.update(self._absorption_fields)
        fields.update(self._pair_fields)
        if self._alerts is not None:
            self._watch_alerts(fields, mono_now)
        if self._meter is not None:
            fields.update(self._meter.base_fields())
            # Apart from the loads, so a load the node file disables still
            # reports what it draws, and nothing that reads the loads sees
            # one it does not drive.
            document["figures"] = self._meter.figures()

        try:
            self._publish(self._published_path or files.PUBLISHED, document)
        except Exception:
            # Publishing is how somebody finds out. Controlling is the job.
            pass

    def close(self):
        for pin in self._relays.values():
            pin.close()

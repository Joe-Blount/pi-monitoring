"""The load decision, exercised where it is awkward rather than where it is easy.

Every clock here is injected. Nothing in these tests waits, and nothing reads
the time of day, so a battery can be walked down through every threshold and
back up again in microseconds and the answers are the same on any machine at
any hour.
"""

import copy
import datetime
import itertools
import zoneinfo

import pytest

from monitoring.control import decide

ZONE = zoneinfo.ZoneInfo("America/Chicago")

#: A day in late June, which is where the solar windows are tightest.
DAY = datetime.date(2026, 6, 21)
SUNRISE = datetime.datetime(2026, 6, 21, 6, 10, tzinfo=ZONE)
SUNSET = datetime.datetime(2026, 6, 21, 20, 53, tzinfo=ZONE)

#: Yesterday, today and tomorrow, because a window measured from an event can
#: reach across midnight and the hour after midnight belongs to a window
#: anchored on the day before. Times are within a minute either side at this
#: latitude in June, which is close enough for a window measured in hours.
DAY_BEFORE = datetime.timedelta(days=1)
SUNS = [
    {"sunrise": SUNRISE - DAY_BEFORE, "sunset": SUNSET - DAY_BEFORE},
    {"sunrise": SUNRISE, "sunset": SUNSET},
    {"sunrise": SUNRISE + DAY_BEFORE, "sunset": SUNSET + DAY_BEFORE},
]

HOUR = datetime.timedelta(hours=1)

#: The shipped camera ladder, as the node file declares it.
LADDER = {
    "source": {"device": "bms", "field": "state_of_charge_pct"},
    "stale_after": 600.0,
    "release_margin_pct": 15.0,
    "enter_after_readings": 2,
    "restore_dwell": 0.0,
    "floor": {
        "sources": [{"device": "bms", "field": "cell_min_volts",
                     "shed_below": 3.15, "restore_above": 3.25}],
    },
    "tiers": [
        {"below_pct": 50.0, "schedule": {"type": "clock",
                                         "on_from": 5 * 60, "on_to": 22 * 60}},
        {"below_pct": 25.0, "schedule": {
            "type": "solar",
            "on_windows": [
                {"from": ["sunrise", -HOUR], "to": ["sunrise", 2 * HOUR]},
                {"from": ["sunset", -2 * HOUR], "to": ["sunset", HOUR]},
            ]}},
        {"below_pct": 10.0, "schedule": {"type": "never"}},
    ],
}

#: The ladder with no minimum run or off time, which most tests want. A timer
#: holding a relay is correct behaviour and it would mask every assertion
#: about what the ladder decided, so the two are exercised separately.
SPEC = {"type": "dc_branch", "shed_ladder": LADDER,
        "min_run": 0.0, "min_off": 0.0}

#: The timings the node file actually ships, used only by the tests about
#: them.
TIMED = dict(SPEC, min_run=600.0, min_off=1800.0)

#: A floor with a second source on a different bus and in different units.
#: The battery arrives over Bluetooth from a device that is routinely quiet
#: for minutes, and the charge controller is wired, resident and reports every
#: thirty seconds. Each source carries its own bounds, because a cell voltage
#: and a pack voltage share no scale.
TWO_SOURCE = dict(LADDER, floor={"sources": [
    {"device": "bms", "field": "cell_min_volts",
     "shed_below": 3.15, "restore_above": 3.25},
    {"device": "mppt", "field": "battery_volts",
     "shed_below": 12.6, "restore_above": 13.0},
]})


def at(hour, minute=0):
    return datetime.datetime(2026, 6, 21, hour, minute, tzinfo=ZONE)


def reading(soc=None, cell=None, age=0.0, device="bms"):
    fields = {}
    if soc is not None:
        fields["state_of_charge_pct"] = soc
    if cell is not None:
        fields["cell_min_volts"] = cell
    return {device: {"fields": fields, "age_seconds": age}}


def run(soc=None, cell=3.30, now=None, state=None, switches=None,
        clock_trusted=True, mono=0.0, spec=None, blocked=False,
        charge_known=True):
    """One pass of the whole decision for a single camera load."""
    decisions, new_state = decide.decide(
        now or at(12), mono, clock_trusted,
        reading(soc, cell), switches or {"shedding_enabled": True, "loads": {}},
        {"cameras": spec or SPEC}, state or {}, SUNS, blocked=blocked,
        charge_known=charge_known)
    return decisions["cameras"], new_state


#: An expiry comfortably ahead of every `at()` in this file, and one behind
#: it. Expressed against the same clock the schedules use, so a passing test
#: cannot depend on two clocks disagreeing.
LATER = at(23, 59).timestamp()
EARLIER = at(0, 1).timestamp()


def settle(soc, mono=0.0, **kwargs):
    """Feed the same reading until the latches stop moving.

    A tier needs consecutive readings to latch, so a test about what a tier
    does must first get the tier latched. Doing that explicitly here keeps
    every later assertion about the schedule rather than about the count.
    """
    state = kwargs.pop("state", {})
    decision = None
    for step in range(LADDER["enter_after_readings"]):
        decision, state = run(soc, state=state, mono=mono + step, **kwargs)
    return decision, state


# -- latching ---------------------------------------------------------------

def test_a_tier_needs_consecutive_readings_before_it_latches():
    """One glitched sample must not latch a tier whose release is fifteen
    points away, which in winter is weeks."""
    decision, state = run(45.0, now=at(23))
    assert decision.connected, "latched on a single reading"
    decision, state = run(45.0, now=at(23), state=state)
    assert not decision.connected


def test_a_reading_below_a_tier_not_yet_confirmed_says_so():
    decision, _ = run(45.0, now=at(23))
    assert "below" in decision.reason
    assert "1 of 2 readings" in decision.reason
    assert "above every threshold" not in decision.reason


def test_a_reading_back_above_the_entry_resets_the_count():
    """Two readings below must mean two in a row, or a sensor flickering
    around the threshold latches on the second flicker."""
    _, state = run(45.0, now=at(23))
    _, state = run(60.0, now=at(23), state=state)
    decision, state = run(45.0, now=at(23), state=state)
    assert decision.connected, "the count survived a reading above entry"


@pytest.mark.parametrize("soc,latched", [
    (60.0, 0),
    (45.0, 1),
    (24.0, 2),
    (9.0, 3),
])
def test_the_latched_set_matches_the_state_of_charge(soc, latched):
    decision, _ = settle(soc)
    assert decision.tier == latched


def test_tiers_release_one_at_a_time_on_the_way_up():
    """The ratchet the owner asked for. Each tier holds until the source is
    fifteen points clear of its own entry, so recovering past one threshold
    does not release the ones below it."""
    _, state = settle(9.0)
    for soc, expected in ((22.0, 3), (26.0, 2), (41.0, 1), (66.0, 0)):
        decision, state = run(soc, state=state)
        assert decision.tier == expected, soc


def test_a_deeper_tier_is_never_latched_without_the_shallower_ones():
    """The invariant the intersection rule relies on: the latched set is a
    prefix of the ladder. It holds only because the tiers descend strictly
    and share one release margin."""
    state = {}
    for soc in (70.0, 60.0, 49.0, 40.0, 30.0, 24.0, 20.0, 11.0, 9.0, 5.0,
                12.0, 26.0, 30.0, 44.0, 52.0, 66.0, 80.0):
        for _ in range(2):
            _, state = run(soc, state=state)
        latched = [state["cameras"]["latched"].get(str(i), False)
                   for i in range(len(LADDER["tiers"]))]
        assert latched == sorted(latched, reverse=True), (soc, latched)


def test_a_falling_source_never_restores_power():
    """Monotonicity over a trajectory, which is the invariant that matters.
    Asserted over a walk rather than between two isolated calls, because the
    latches are what make it true and a stateless check would pass without
    them."""
    state = {}
    allowed = True
    for soc in (100.0, 80.0, 60.0, 50.0, 49.0, 40.0, 30.0, 26.0, 24.0, 20.0,
                12.0, 10.0, 9.0, 1.0):
        for _ in range(2):
            decision, state = run(soc, now=at(12), state=state)
        if not decision.connected:
            allowed = False
        assert decision.connected is False or allowed, (
            "power came back at %s while the source was still falling" % soc)


def test_a_source_exactly_at_a_tier_entry_does_not_latch_it():
    """Entry is strictly below. From an unlatched start, feeding the entry
    value itself must not latch, or every threshold is one point lower than
    the node file says."""
    state = {}
    for _ in range(LADDER["enter_after_readings"] + 1):
        decision, state = run(50.0, now=at(23), state=state)
    assert decision.connected, "latched at exactly its own entry"
    assert decision.tier == 0


def test_the_entry_and_release_of_adjacent_tiers_may_coincide():
    """With a margin of fifteen the ten tier releases above twenty-five and
    the twenty-five tier enters below it. At exactly twenty-five neither
    fires: the deeper tier stays latched and the shallower does not newly
    latch. The conservative answer, and the shipped ladder relies on the
    validator permitting it."""
    _, state = settle(9.0)
    decision, state = run(25.0, state=state)
    assert state["cameras"]["latched"]["2"] is True, "released at its boundary"
    decision, state = run(25.0, state=state)
    assert decision.tier == 3


def test_readings_either_side_of_a_stale_gap_are_not_consecutive():
    """Consecutive has to mean consecutive, or the requirement is none.

    With five minute readings and a ten minute staleness limit, a value below
    entry, a quiet radio, and the same value again would otherwise latch a
    tier on two samples that could be an hour apart.
    """
    fresh = {"bms": {"fields": {"state_of_charge_pct": 44.0},
                     "age_seconds": 1.0}}
    quiet = {"bms": {"fields": {"state_of_charge_pct": 44.0},
                     "age_seconds": 100_000.0}}
    state = {}
    for step, readings in enumerate((fresh, quiet, fresh)):
        decisions, state = decide.decide(
            at(23), float(step), True, readings,
            {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
            state, SUNS)
    assert decisions["cameras"].connected, (
        "a tier latched on two readings separated by a stale gap")


def test_a_tier_releases_only_after_the_restore_dwell():
    """The failure this guards is restoring on a charging spike.

    A tier whose source jumps clear of its release for one reading has not
    recovered; it has seen the charger come on. The entry side is counted in
    readings and this side is timed, because a spike lasts seconds whatever
    the sensor rate.
    """
    patient = dict(LADDER, restore_dwell=900.0)
    spec = dict(SPEC, shed_ladder=patient)

    decision, state = settle(45.0, now=at(23), spec=spec)
    assert not decision.connected

    decision, state = run(66.0, now=at(23), mono=100.0, state=state, spec=spec)
    assert not decision.connected, "released on the first reading above"

    decision, state = run(66.0, now=at(23), mono=200.0, state=state, spec=spec)
    assert not decision.connected, "released before the dwell expired"

    decision, state = run(66.0, now=at(23), mono=1100.0, state=state,
                          spec=spec)
    assert decision.connected, "never released after the dwell expired"


def test_a_source_dipping_back_restarts_the_restore_dwell():
    """Otherwise the dwell measures from the first moment the source was ever
    clear, and a value flickering across the release would accumulate credit
    it has not earned."""
    patient = dict(LADDER, restore_dwell=900.0)
    spec = dict(SPEC, shed_ladder=patient)
    decision, state = settle(45.0, now=at(23), spec=spec)

    # Clear at 100, back below at 200, clear again at 300. A dwell that
    # restarted correctly now expires at 1200; one that kept the original
    # stamp would expire at 1000. The probe at 1100 is the only moment the
    # two answers differ, which is why it is there.
    for mono, soc in ((100.0, 66.0), (200.0, 55.0), (300.0, 66.0)):
        decision, state = run(soc, now=at(23), mono=mono, state=state,
                              spec=spec)

    decision, state = run(66.0, now=at(23), mono=1100.0, state=state,
                          spec=spec)
    assert not decision.connected, (
        "released at 1100, so the dwell was still measured from 100 and the "
        "dip below release did not restart it")

    decision, state = run(66.0, now=at(23), mono=1300.0, state=state,
                          spec=spec)
    assert decision.connected, "never released after the restarted dwell"


def test_a_source_falling_back_under_the_entry_restarts_the_restore_dwell():
    """The dwell measures time continuously clear of the release. A source
    that falls all the way back under the entry has not been clear at all,
    and the dwell starts again from the next moment it is."""
    patient = dict(LADDER, restore_dwell=900.0)
    spec = dict(SPEC, shed_ladder=patient)
    decision, state = settle(45.0, now=at(23), spec=spec)

    # Clear at 100, under the entry at 200, clear again at 300. A dwell
    # that restarted expires at 1200; one that kept the first stamp expires
    # at 1000. The probe at 1100 is where the two answers differ.
    for mono, soc in ((100.0, 66.0), (200.0, 45.0), (300.0, 66.0)):
        decision, state = run(soc, now=at(23), mono=mono, state=state,
                              spec=spec)

    decision, state = run(66.0, now=at(23), mono=1100.0, state=state,
                          spec=spec)
    assert not decision.connected, (
        "released at 1100, so the dwell was still measured from 100 and the "
        "fall under the entry did not restart it")

    decision, state = run(66.0, now=at(23), mono=1300.0, state=state,
                          spec=spec)
    assert decision.connected, "never released after the restarted dwell"


def test_the_same_sample_seen_twice_is_one_reading():
    """Entry counts readings, and the loop runs far faster than the battery
    answers.

    The loop passes every ten seconds; the battery is read every three
    minutes. So a tier requiring two readings sees any one sample about
    eighteen times. If passes counted, a single bad sample would latch a tier
    whose release is fifteen points and a dwell away, and the cameras would
    stay on the lower schedule until the pack genuinely recovered -- which,
    for a sample that was wrong, is never.
    """
    def pass_through(state, soc, taken_at, mono):
        readings = {"bms": {"fields": {"state_of_charge_pct": soc,
                                       "cell_min_volts": 3.30},
                            "age_seconds": 1.0, "taken_at": taken_at}}
        return decide.decide(at(12), mono, True, readings,
                             {"shedding_enabled": True, "loads": {}},
                             {"cameras": SPEC}, state, SUNS)

    # One sample at 45 percent, seen by five consecutive passes.
    state = {}
    for step in range(5):
        decisions, state = pass_through(state, 45.0, 1000.0, float(step * 10))
    assert not state["cameras"]["latched"].get("0"), (
        "one sample satisfied a requirement for two readings")
    assert decisions["cameras"].connected, (
        "the cameras went off on a single sample")

    # A second sample, with its own stamp, latches the fifty tier.
    decisions, state = pass_through(state, 45.0, 1180.0, 60.0)
    assert state["cameras"]["latched"].get("0") is True


def test_a_reading_without_a_stamp_still_counts():
    """A reader that cannot say when a sample was taken must not stall the
    ladder. Counting every pass is wrong in the direction of latching too
    early; never counting is wrong in the direction of never shedding at
    all, which is the direction that flattens the battery."""
    state = {}
    for step in range(LADDER["enter_after_readings"]):
        _, state = run(45.0, state=state, mono=float(step))
    assert state["cameras"]["latched"].get("0") is True


def test_a_re_read_still_releases_a_tier_on_time():
    """The release side is timed, not counted, so it must keep running
    between samples. Otherwise a battery that recovered and then went quiet
    would hold a schedule it has climbed out of."""
    ladder = dict(LADDER, restore_dwell=300.0)
    spec = dict(SPEC, shed_ladder=ladder)

    def pass_through(state, soc, taken_at, mono):
        readings = {"bms": {"fields": {"state_of_charge_pct": soc,
                                       "cell_min_volts": 3.30},
                            "age_seconds": 1.0, "taken_at": taken_at}}
        return decide.decide(at(12), mono, True, readings,
                             {"shedding_enabled": True, "loads": {}},
                             {"cameras": spec}, state, SUNS)

    state = {}
    for step in range(2):
        _, state = pass_through(state, 45.0, 1000.0 + step * 180, step * 10.0)
    assert state["cameras"]["latched"].get("0") is True

    # Recovered well clear of the release margin, then quiet. The dwell has
    # to expire on the clock, with no new sample arriving.
    _, state = pass_through(state, 70.0, 2000.0, 1000.0)
    assert state["cameras"]["latched"].get("0") is True
    _, state = pass_through(state, 70.0, 2000.0, 1400.0)
    assert state["cameras"]["latched"].get("0") is False


def test_a_decision_leaves_the_state_it_was_given_untouched():
    """Pure means the state goes in and the next one comes out. The loop
    holds the state it passed in until the next is written, and a decision that
    edited it in place would leave two versions of the truth sharing one
    mapping, with the latches moving before the file said so."""
    _, state = settle(45.0, now=at(23))
    before = copy.deepcopy(state)
    run(9.0, now=at(23), state=state)
    run(66.0, now=at(23), state=state)
    run(100.0, cell=3.10, state=state)
    assert state == before


# -- the schedules ----------------------------------------------------------

@pytest.mark.parametrize("hour,minute,connected", [
    (4, 59, False),
    (5, 1, True),
    (12, 0, True),
    (21, 59, True),
    (22, 1, False),
])
def test_the_fifty_tier_runs_between_five_and_twenty_two(hour, minute,
                                                         connected):
    decision, _ = settle(45.0, now=at(hour, minute))
    assert decision.connected is connected


@pytest.mark.parametrize("when,connected", [
    (at(4, 0), False),
    (at(5, 0), False),       # the fifty tier permits it, the dawn window
                             # does not open until 05:10
    (at(5, 30), True),       # inside the dawn window
    (at(6, 30), True),       # inside it
    (at(9, 0), False),       # after it closes at 08:10
    (at(12, 0), False),      # midday is deliberately dark
    (at(19, 30), True),      # inside the dusk window, open from 18:53
    (at(21, 30), True),      # still inside, closes 21:53
    (at(23, 0), False),
])
def test_the_twenty_five_tier_runs_only_in_the_movement_windows(when,
                                                               connected):
    decision, _ = settle(24.0, now=when)
    assert decision.connected is connected


@pytest.mark.parametrize("hour,connected", [
    (21, False),     # before the window opens
    (22, True),      # it opens at 22:00
    (23, True),
    (0, True),       # across midnight
    (4, True),
    (5, False),      # it closes at 05:00
    (12, False),
])
def test_a_clock_window_may_wrap_midnight(hour, connected):
    """The shipped window runs 05:00 to 22:00 and does not wrap, so nothing
    else here reaches this branch. A window written the other way round means
    the two ends of the day rather than the gap between them, and reading it
    as a gap inverts the schedule for every hour.
    """
    wrapped = dict(LADDER)
    wrapped["tiers"] = [{"below_pct": 50.0,
                         "schedule": {"type": "clock",
                                      "on_from": 22 * 60, "on_to": 5 * 60}}]
    decision, _ = settle(45.0, now=at(hour), spec=dict(SPEC,
                                                       shed_ladder=wrapped))
    assert decision.connected is connected


@pytest.mark.parametrize("hour,minute,connected", [
    (20, 0, True),      # inside, before sunset
    (23, 0, True),      # inside, after sunset
    (0, 30, True),      # inside, and anchored on yesterday's sunset
    (1, 0, False),      # past the end at 00:53
    (12, 0, False),
])
def test_a_solar_window_may_reach_past_midnight(hour, minute, connected):
    """A window is an offset from an event, so a long enough one belongs
    partly to the next calendar day.

    The shipped offset is one hour after sunset, which at this latitude never
    crosses midnight, so nothing else here reaches this. Checking only the
    current day's events clips the tail silently, and the clipped hour is the
    one after midnight.
    """
    reaching = dict(LADDER)
    reaching["tiers"] = [{"below_pct": 25.0, "schedule": {
        "type": "solar",
        "on_windows": [{"from": ["sunset", -HOUR], "to": ["sunset", 4 * HOUR]}],
    }}]
    decision, _ = settle(24.0, now=at(hour, minute),
                         spec=dict(SPEC, shed_ladder=reaching))
    assert decision.connected is connected


def test_the_ten_tier_never_runs():
    for hour in (0, 6, 7, 12, 19, 20, 23):
        decision, _ = settle(9.0, now=at(hour))
        assert not decision.connected, hour


def test_every_latched_tier_must_permit_it_not_just_the_deepest():
    """Intersection rather than deepest-tier-decides.

    Needs a ladder whose deeper window reaches outside the shallower tier's
    permitted period, which the shipped config never does: its windows sit
    inside 05:00 to 22:00 with minutes to spare all year. So this uses a
    synthetic ladder, because a test built on the real one cannot tell the two
    rules apart.
    """
    narrow = dict(LADDER)
    narrow["tiers"] = [
        {"below_pct": 50.0, "schedule": {"type": "clock",
                                         "on_from": 8 * 60, "on_to": 20 * 60}},
        dict(LADDER["tiers"][1]),
        dict(LADDER["tiers"][2]),
    ]
    spec = dict(SPEC, shed_ladder=narrow)

    # 21:00 is inside the dusk window and outside the shallow tier's period.
    decision, _ = settle(24.0, now=at(21), spec=spec)
    assert not decision.connected, (
        "the deeper tier's window was honoured past the shallower tier's "
        "permitted period, which is more power at a lower state of charge")


def test_every_boundary_is_tested_on_the_boundary():
    """Either side of a threshold cannot tell < from <=.

    Each case here sits exactly on a comparison, which is the only place an
    inclusive and an exclusive version of it disagree. Grouped in one test
    because they are one idea, and each assertion names the comparison it
    pins.
    """
    # A clock window includes its opening minute and excludes its closing one,
    # so the period is seventeen hours rather than seventeen hours and a
    # minute, and two adjacent windows cannot both own 22:00.
    decision, _ = settle(45.0, now=at(5, 0))
    assert decision.connected, "05:00 is inside the window that opens at 05:00"
    decision, _ = settle(45.0, now=at(22, 0))
    assert not decision.connected, "22:00 is outside the window that closes there"

    # A solar window, the same way round.
    decision, _ = settle(24.0, now=SUNRISE - HOUR)
    assert decision.connected, "the window opens at sunrise minus an hour"
    decision, _ = settle(24.0, now=SUNRISE + 2 * HOUR)
    assert not decision.connected, "and closes at sunrise plus two"

    # The floor sheds strictly below, so a cell resting exactly on the
    # shedding bound is not yet a fault.
    decision, _ = run(100.0, cell=3.15)
    assert decision.connected, "3.15 is not below 3.15"

    # And releases strictly above, so resting exactly on the restoring bound
    # still holds.
    _, state = run(100.0, cell=3.10)
    decision, _ = run(100.0, cell=3.25, state=state)
    assert not decision.connected, "3.25 is not above 3.25"

    # An override expires at its expiry rather than after it.
    expiring = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": at(12).timestamp()}}}
    decision, _ = settle(9.0, now=at(12), switches=expiring)
    assert not decision.connected, "an override applied at its own expiry"

    # A reading exactly at the staleness limit is still usable: the limit is
    # how old a reading may be, not how old it may not be.
    readings = {"bms": {"fields": {"state_of_charge_pct": 45.0},
                        "age_seconds": LADDER["stale_after"]}}
    state = {}
    for step in range(LADDER["enter_after_readings"]):
        decisions, state = decide.decide(
            at(23), float(step), True, readings,
            {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
            state, SUNS)
    assert not decisions["cameras"].connected, (
        "a reading exactly at the staleness limit was discarded")


# -- the floor --------------------------------------------------------------

def test_the_floor_sheds_whatever_the_tiers_say():
    decision, _ = run(100.0, cell=3.10, now=at(12))
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR
    assert "3.150" in decision.reason or "3.15" in decision.reason


def test_the_floor_holds_until_a_reading_clears_it():
    """Released only strictly above the restoring bound, so a cell sagging
    under load cannot chatter the relay."""
    _, state = run(100.0, cell=3.10)
    decision, state = run(100.0, cell=3.20, state=state)
    assert not decision.connected, "released between the two bounds"
    decision, state = run(100.0, cell=3.30, state=state)
    assert decision.connected


def test_the_floor_survives_an_override():
    """A floor an override can defeat is not a floor."""
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": LATER}}}
    decision, _ = run(100.0, cell=3.10, switches=switches)
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR


def test_the_floor_survives_shedding_being_switched_off():
    decision, _ = run(100.0, cell=3.10,
                      switches={"shedding_enabled": False, "loads": {}})
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR


def test_the_floor_ignores_the_minimum_run_time():
    """A minimum run time that held a load up while a cell sat under its
    floor would defeat the one rule with nothing above it."""
    _, state = run(100.0, cell=3.30, mono=0.0, spec=TIMED)
    decision, _ = run(100.0, cell=3.10, mono=1.0, state=state, spec=TIMED)
    assert not decision.connected


def test_the_floor_needs_no_clock():
    decision, _ = run(100.0, cell=3.10, clock_trusted=False)
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR


def test_a_second_floor_source_can_shed_when_the_first_is_quiet():
    """The battery arrives over Bluetooth from a device that goes quiet for
    minutes. A ladder with one source hangs on the least reliable thing on
    the node, so an independently wired source can shed on its own."""
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)
    readings = {"bms": {"fields": {}, "age_seconds": 9999.0},
                "mppt": {"fields": {"battery_volts": 12.1},
                         "age_seconds": 5.0}}
    decisions, _ = decide.decide(
        at(12), 0.0, True, readings,
        {"shedding_enabled": True, "loads": {}}, {"cameras": spec}, {}, SUNS)
    assert not decisions["cameras"].connected
    assert decisions["cameras"].reason_code == decide.FLOOR


def test_a_healthy_source_is_judged_against_its_own_bounds():
    """Each floor source carries its own, because they share no scale.

    One pair of bounds for both compares a perfectly good cell at 3.30
    against a pack threshold of 12.6 and sheds the cameras forever.
    """
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)
    readings = {"bms": {"fields": {"state_of_charge_pct": 100.0,
                                   "cell_min_volts": 3.30},
                        "age_seconds": 1.0},
                "mppt": {"fields": {"battery_volts": 13.4},
                         "age_seconds": 1.0}}
    decisions, _ = decide.decide(
        at(12), 0.0, True, readings,
        {"shedding_enabled": True, "loads": {}}, {"cameras": spec}, {}, SUNS)
    assert decisions["cameras"].connected, decisions["cameras"].reason


def test_a_latched_floor_holds_when_its_source_goes_quiet():
    """Releasing a shed because a radio went quiet is the wrong direction.
    The floor holds with no time limit and says it is holding."""
    _, state = run(100.0, cell=3.10)
    decisions, state = decide.decide(
        at(12), 1.0, True,
        {"bms": {"fields": {}, "age_seconds": 1.0}},
        {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
        state, SUNS)
    assert not decisions["cameras"].connected
    assert "nothing readable to clear it" in decisions["cameras"].reason


def test_a_floor_latched_by_a_source_no_longer_declared_holds():
    """The state outlives an edit to the node file within one boot. A latch
    owned by a source the ladder no longer names has nothing that can speak
    for it, so it holds rather than releasing, and says it is holding."""
    two = dict(SPEC, shed_ladder=TWO_SOURCE)
    readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                   "cell_min_volts": 3.30},
                        "age_seconds": 1.0},
                "mppt": {"fields": {"battery_volts": 12.1},
                         "age_seconds": 1.0}}
    decisions, state = decide.decide(
        at(12), 0.0, True, readings, {"shedding_enabled": True, "loads": {}},
        {"cameras": two}, {}, SUNS)
    assert decisions["cameras"].reason_code == decide.FLOOR
    assert "battery_volts" in decisions["cameras"].reason

    # The pack source is removed from the ladder and the controller carries
    # on with the state it had. The cell is fine; the pack cannot be asked.
    decisions, _ = decide.decide(
        at(12), 1.0, True, readings, {"shedding_enabled": True, "loads": {}},
        {"cameras": SPEC}, state, SUNS)
    assert not decisions["cameras"].connected, (
        "a floor was released by removing the source that latched it")
    assert decisions["cameras"].reason_code == decide.FLOOR
    assert "nothing readable to clear it" in decisions["cameras"].reason


def test_a_stale_floor_reading_cannot_release_a_latched_floor():
    """The dangerous direction. A cell record frozen at 3.30 from before the
    sag would otherwise read as proof the pack had recovered."""
    _, state = run(100.0, cell=3.10)
    decisions, _ = decide.decide(
        at(12), 1.0, True,
        {"bms": {"fields": {"cell_min_volts": 3.30},
                 "age_seconds": 100_000.0}},
        {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
        state, SUNS)
    assert not decisions["cameras"].connected


def test_a_value_between_the_floor_bounds_does_not_shed_from_an_unlatched_start():
    """The hysteresis is two thresholds, not one. Without the latch check a
    cell at 3.20 would shed on first sight and the restoring bound would
    become the shedding bound."""
    decision, _ = run(100.0, cell=3.20)
    assert decision.connected


def test_a_floor_latched_by_one_source_is_not_released_by_another():
    """Any source may latch the floor; only the one that latched it may
    release it.

    A pack voltage cannot see one weak cell: a cell at 3.10 beside three at
    3.43 reads as a 13.39 V pack, clear of any pack bound. If either source
    could release, the self-reinforcing trajectory is shedding most of the
    load, which raises the pack voltage as a direct result, which clears a
    floor the cell tripped, which reconnects the load onto the weak cell.
    """
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)

    def pass_through(state, cell_age, cell, pack):
        readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                        "cell_min_volts": cell},
                            "age_seconds": cell_age},
                    "mppt": {"fields": {"battery_volts": pack},
                             "age_seconds": 1.0}}
        return decide.decide(at(12), 0.0, True, readings,
                             {"shedding_enabled": True, "loads": {}},
                             {"cameras": spec}, state, SUNS)

    decisions, state = pass_through({}, 1.0, 3.10, 13.2)
    assert not decisions["cameras"].connected

    # The battery radio goes quiet, which it does routinely, and the pack
    # voltage rises because the load was just shed.
    decisions, state = pass_through(state, 100_000.0, 3.10, 13.6)
    assert not decisions["cameras"].connected, (
        "the pack source released a floor the cell tripped")
    assert "nothing readable to clear it" in decisions["cameras"].reason

    # Only the cell can clear it.
    decisions, state = pass_through(state, 1.0, 3.30, 13.6)
    assert decisions["cameras"].connected


def test_an_unresolved_floor_does_not_change_hands():
    """The owner rule is reached by a second route, and closed on both.

    Ownership asymmetry is worthless if ownership itself can move. A cell
    trips the floor and the battery radio then goes quiet, which it does
    routinely. The pack, which is wired and always readable, is sagging under
    the same condition and would take the latch over. The pack then recovers
    -- which shedding this load alone can do, since it is most of the draw --
    and the new owner is satisfied, so the floor clears with nothing ever
    having said the weak cell came back.
    """
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)

    def pass_through(state, cell_age, cell, pack):
        readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                       "cell_min_volts": cell},
                            "age_seconds": cell_age},
                    "mppt": {"fields": {"battery_volts": pack},
                             "age_seconds": 1.0}}
        return decide.decide(at(12), 0.0, True, readings,
                             {"shedding_enabled": True, "loads": {}},
                             {"cameras": spec}, state, SUNS)

    decisions, state = pass_through({}, 1.0, 3.10, 13.2)
    assert not decisions["cameras"].connected
    assert "cell_min_volts" in decisions["cameras"].reason

    # The radio goes quiet while the pack is below its own bound. The pack
    # may not become the owner.
    decisions, state = pass_through(state, 100_000.0, 3.10, 12.1)
    assert not decisions["cameras"].connected
    assert "nothing readable to clear it" in decisions["cameras"].reason, (
        "the pack took over a latch the cell owns")

    # The pack recovers on its own. The cell has not been heard from.
    decisions, state = pass_through(state, 100_000.0, 3.10, 13.6)
    assert not decisions["cameras"].connected, (
        "a pack recovery cleared a floor the cell tripped")

    # Only the cell can clear it.
    decisions, state = pass_through(state, 1.0, 3.30, 13.6)
    assert decisions["cameras"].connected


def test_the_load_does_not_flicker_back_when_one_floor_source_recovers():
    """A resolved latch is not a licence to reconnect onto the other source.

    The cell recovers while the pack sits under its own bound. If releasing
    the cell's latch let the load back, the entry test would latch again on
    the very next pass, so the load would be connected for exactly one loop
    interval. On the camera branch that is a recorder power cycle onto a bank
    the pack says is below its floor, and the timers cannot absorb it because
    the floor is exempt from them.
    """
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)

    def pass_through(state, cell, pack):
        readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                       "cell_min_volts": cell},
                            "age_seconds": 1.0},
                    "mppt": {"fields": {"battery_volts": pack},
                             "age_seconds": 1.0}}
        return decide.decide(at(12), 0.0, True, readings,
                             {"shedding_enabled": True, "loads": {}},
                             {"cameras": spec}, state, SUNS)

    decisions, state = pass_through({}, 3.10, 13.2)
    assert not decisions["cameras"].connected

    for pass_number in range(3):
        decisions, state = pass_through(state, 3.30, 12.0)
        assert not decisions["cameras"].connected, (
            "the load came back on pass %d with the pack under its floor"
            % pass_number)
        assert "battery_volts" in decisions["cameras"].reason

    # Both clear, and only then does it come back.
    decisions, state = pass_through(state, 3.30, 13.6)
    assert decisions["cameras"].connected


def test_a_recovered_owner_hands_the_floor_over_only_on_a_live_reading():
    """The other source has to be readable and under its own bound. A quiet
    second source must not keep a resolved floor latched, or a radio going
    silent would be enough to hold a shed with nothing saying it should."""
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)
    readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                   "cell_min_volts": 3.10},
                        "age_seconds": 1.0},
                "mppt": {"fields": {"battery_volts": 12.0},
                         "age_seconds": 1.0}}
    decisions, state = decide.decide(
        at(12), 0.0, True, readings, {"shedding_enabled": True, "loads": {}},
        {"cameras": spec}, {}, SUNS)
    assert not decisions["cameras"].connected

    recovered = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                    "cell_min_volts": 3.30},
                         "age_seconds": 1.0},
                 "mppt": {"fields": {"battery_volts": 12.0},
                          "age_seconds": 100_000.0}}
    decisions, _ = decide.decide(
        at(12), 0.0, True, recovered,
        {"shedding_enabled": True, "loads": {}}, {"cameras": spec}, state,
        SUNS)
    assert decisions["cameras"].connected, decisions["cameras"].reason


def test_a_second_source_resting_on_its_bound_does_not_keep_a_resolved_floor():
    """The second look sheds strictly below, like the entry. A pack resting
    exactly on its shedding bound as the cell clears is not yet a fault, so
    the load comes back rather than the pack taking the latch over."""
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)

    def pass_through(state, cell, pack):
        readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                       "cell_min_volts": cell},
                            "age_seconds": 1.0},
                    "mppt": {"fields": {"battery_volts": pack},
                             "age_seconds": 1.0}}
        return decide.decide(at(12), 0.0, True, readings,
                             {"shedding_enabled": True, "loads": {}},
                             {"cameras": spec}, state, SUNS)

    decisions, state = pass_through({}, 3.10, 12.6)
    assert not decisions["cameras"].connected
    assert "cell_min_volts" in decisions["cameras"].reason

    decisions, _ = pass_through(state, 3.30, 12.6)
    assert decisions["cameras"].connected, "12.6 is not below 12.6"


#: Each floor source, at every position that means something to it: under
#: its shedding bound, between the two bounds, clear of its restoring bound,
#: and unreadable.
FLOOR_CELLS = (3.10, 3.20, 3.30, None)
FLOOR_PACKS = (12.1, 12.8, 13.6, None)


def test_the_floor_never_lets_a_load_run_under_any_source_bound():
    """The one invariant the floor exists for, over every path into it.

    The hand-written tests above each walk one route. This walks all of them:
    three conditions in sequence, from every combination of the two sources'
    meaningful positions, each held several passes. The state machine has
    enough memory in it -- which source owns the latch, whether it was
    latched, the counters -- that reaching a bad state takes a particular
    history rather than a particular reading, and a history is the thing a
    hand-written test is least likely to guess.

    A load connected while a readable source sits under its own shedding
    bound is a fault whatever the route, so that is what is asserted.
    """
    spec = dict(SPEC, shed_ladder=dict(
        TWO_SOURCE, enter_after_readings=1, restore_dwell=0.0))
    bounds = {"bms": 3.15, "mppt": 12.6}

    def readings(cell, pack):
        return {"bms": {"fields": {
                    "state_of_charge_pct": 90.0,
                    **({} if cell is None else {"cell_min_volts": cell})},
                    "age_seconds": 1.0},
                "mppt": {"fields": (
                    {} if pack is None else {"battery_volts": pack}),
                    "age_seconds": 1.0}}

    conditions = list(itertools.product(FLOOR_CELLS, FLOOR_PACKS))
    for history in itertools.product(conditions, repeat=3):
        state = {}
        for cell, pack in history:
            for _ in range(3):
                decisions, state = decide.decide(
                    at(12), 0.0, True, readings(cell, pack),
                    {"shedding_enabled": True, "loads": {}},
                    {"cameras": spec}, state, SUNS)
                decision = decisions["cameras"]
                under = [name for name, bound in bounds.items()
                         if (cell if name == "bms" else pack) is not None
                         and (cell if name == "bms" else pack) < bound]
                assert not (decision.connected and under), (
                    "connected with %s under bound, after %s: %s"
                    % (", ".join(under), history, decision.reason))

                # The mirror, which catches the opposite failure: a latch
                # nothing can clear. A floor held while every source is
                # readable and clear of its own restoring bound is a load
                # shed for ever on a battery that recovered, and the only
                # way out of it is a visit.
                clear = ((cell is not None and cell > 3.25)
                         and (pack is not None and pack > 13.0))
                assert not (clear and decision.reason_code == decide.FLOOR), (
                    "floor held with both sources clear, after %s: %s"
                    % (history, decision.reason))


def test_either_floor_source_can_latch_on_its_own():
    """The asymmetry is only on release. A second, independently wired
    source exists so that it can shed when the first is unreliable."""
    spec = dict(SPEC, shed_ladder=TWO_SOURCE)
    readings = {"bms": {"fields": {"state_of_charge_pct": 60.0,
                                    "cell_min_volts": 3.30},
                        "age_seconds": 1.0},
                "mppt": {"fields": {"battery_volts": 12.1},
                         "age_seconds": 1.0}}
    decisions, _ = decide.decide(
        at(12), 0.0, True, readings,
        {"shedding_enabled": True, "loads": {}}, {"cameras": spec}, {}, SUNS)
    assert not decisions["cameras"].connected
    assert decisions["cameras"].reason_code == decide.FLOOR
    assert "battery_volts" in decisions["cameras"].reason


#: A floor that trusts the battery's own cells whenever they can be read, and
#: falls back to pack voltages only while they cannot. A pack voltage read at
#: the far end of the wiring sags with the load current, so as a peer of the
#: cell it sheds a healthy bank every time a load starts.
FALLBACK = dict(LADDER, floor={"sources": [
    {"device": "bms", "field": "cell_min_volts",
     "shed_below": 3.15, "restore_above": 3.25, "fallback": False},
    {"device": "shunt", "field": "shunt_volts",
     "shed_below": 12.6, "restore_above": 13.0, "fallback": True},
    {"device": "mppt", "field": "battery_volts",
     "shed_below": 12.6, "restore_above": 13.0, "fallback": True},
]})


def _fallback_pass(state, cell, pack, shunt=None, cell_age=1.0):
    """One pass of the fallback floor. None for a source means unreadable."""
    readings = {"bms": {"fields": {
                    "state_of_charge_pct": 90.0,
                    **({} if cell is None else {"cell_min_volts": cell})},
                    "age_seconds": cell_age},
                "mppt": {"fields": (
                    {} if pack is None else {"battery_volts": pack}),
                    "age_seconds": 1.0},
                "shunt": {"fields": (
                    {} if shunt is None else {"shunt_volts": shunt}),
                    "age_seconds": 1.0}}
    decisions, state = decide.decide(
        at(12), 0.0, True, readings, {"shedding_enabled": True, "loads": {}},
        {"cameras": dict(SPEC, shed_ladder=FALLBACK)}, state, SUNS)
    return decisions["cameras"], state


def test_a_fallback_source_cannot_shed_while_the_primary_reads():
    """A pack voltage sagging under a camera start is not a flat battery
    when the cells say otherwise."""
    decision, _ = _fallback_pass({}, cell=3.28, pack=12.5, shunt=12.5)
    assert decision.connected, decision.reason


def test_a_fallback_source_sheds_while_the_primary_is_quiet():
    decision, _ = _fallback_pass({}, cell=None, pack=12.1, shunt=13.1)
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR
    assert "battery_volts" in decision.reason


def test_a_stale_primary_counts_as_quiet():
    decision, _ = _fallback_pass({}, cell=3.28, pack=13.1, shunt=12.1,
                                 cell_age=100_000.0)
    assert not decision.connected
    assert "shunt_volts" in decision.reason


def test_a_primary_that_reads_clear_releases_a_fallback_shed():
    """The cells are the authority once they can be read again, so a shed
    the pack voltage took while they were quiet ends when they say the bank
    is healthy, whatever the pack voltage still reads."""
    _, state = _fallback_pass({}, cell=None, pack=12.1)
    decision, _ = _fallback_pass(state, cell=3.30, pack=12.1)
    assert decision.connected, decision.reason


def test_a_primary_between_its_bounds_holds_a_fallback_shed():
    """Returning between its own bounds the primary has not cleared, so the
    shed holds on the primary's live reading until it does."""
    _, state = _fallback_pass({}, cell=None, pack=12.1)
    decision, state = _fallback_pass(state, cell=3.20, pack=13.6)
    assert not decision.connected
    assert "cell_min_volts" in decision.reason
    decision, _ = _fallback_pass(state, cell=3.30, pack=13.6)
    assert decision.connected, decision.reason


def test_a_primary_that_reads_inside_a_fallback_shed_takes_it_over():
    """Once the cell has been heard short of its restoring bound, the shed
    is the cell's to clear. A pack voltage risen only because the load was
    shed must not release it when the cell goes quiet again."""
    _, state = _fallback_pass({}, cell=None, pack=12.1)
    decision, state = _fallback_pass(state, cell=3.20, pack=13.6)
    assert state["cameras"]["floor_latched_by"] == "bms.cell_min_volts"
    decision, state = _fallback_pass(state, cell=None, pack=13.6)
    assert not decision.connected, (
        "a fallback released a shed the cell had not cleared")
    assert "nothing readable to clear it" in decision.reason


def test_a_fallback_cannot_release_a_shed_the_primary_holds():
    """A pack voltage cannot see one weak cell, and shedding the load raises
    the pack voltage by itself."""
    _, state = _fallback_pass({}, cell=3.10, pack=13.2)
    decision, state = _fallback_pass(state, cell=None, pack=13.6, shunt=13.6)
    assert not decision.connected
    assert "nothing readable to clear it" in decision.reason


def test_a_fallback_shed_passes_between_fallbacks_only_by_their_own_rules():
    """While the primary is quiet the fallbacks behave as peers: either may
    shed, and only the one that shed may release."""
    _, state = _fallback_pass({}, cell=None, pack=12.1, shunt=13.6)
    decision, state = _fallback_pass(state, cell=None, pack=None, shunt=13.6)
    assert not decision.connected, (
        "the shunt released a shed the charge controller took")
    decision, _ = _fallback_pass(state, cell=None, pack=13.6, shunt=13.6)
    assert decision.connected, decision.reason


def test_a_fallback_shed_passes_to_the_primary_furthest_from_clear():
    """With two primaries, the one that has tripped holds the shed. The
    other recovering past its restoring bound does not release it."""
    ladder = dict(LADDER, floor={"sources": [
        {"device": "a", "field": "v", "shed_below": 3.15,
         "restore_above": 3.25},
        {"device": "b", "field": "v", "shed_below": 3.15,
         "restore_above": 3.25},
        {"device": "mppt", "field": "battery_volts", "shed_below": 12.6,
         "restore_above": 13.0, "fallback": True}]})
    spec = dict(SPEC, shed_ladder=ladder)

    def pass_through(state, first, second):
        readings = {"bms": {"fields": {"state_of_charge_pct": 90.0},
                            "age_seconds": 1.0},
                    "mppt": {"fields": {"battery_volts": 12.0},
                             "age_seconds": 1.0}}
        for device, value in (("a", first), ("b", second)):
            readings[device] = {"fields": ({} if value is None
                                           else {"v": value}),
                                "age_seconds": 1.0}
        decisions, state = decide.decide(
            at(12), 0.0, True, readings,
            {"shedding_enabled": True, "loads": {}}, {"cameras": spec},
            state, SUNS)
        return decisions["cameras"], state

    _, state = pass_through({}, None, None)
    for first, second in ((3.20, 3.10), (3.30, 3.20), (3.20, 3.22),
                          (3.30, 3.22)):
        decision, state = pass_through(state, first, second)
        assert not decision.connected, (
            "released with the primaries at %s and %s" % (first, second))
    decision, _ = pass_through(state, 3.30, 3.30)
    assert decision.connected, decision.reason


FALLBACK_SHUNTS = (12.1, 12.8, 13.6, None)


def test_the_fallback_floor_follows_the_primary_whenever_it_reads():
    """Every short history of the three sources' meaningful positions.

    While the cell reads, the load runs exactly when no shed is owed to it:
    never with the cell under its shedding bound, and never held by the
    floor with the cell clear of its restoring bound. While the cell is
    quiet, no fallback that reads may sit under its own bound with the load
    running.
    """
    conditions = list(itertools.product(FLOOR_CELLS, FLOOR_PACKS,
                                        FALLBACK_SHUNTS))
    for history in itertools.product(conditions, repeat=2):
        state = {}
        for cell, pack, shunt in history:
            for _ in range(2):
                decision, state = _fallback_pass(state, cell, pack, shunt)
                if cell is not None:
                    assert not (decision.connected and cell < 3.15), (
                        "connected with the cell under its bound, after %s"
                        % (history,))
                    assert not (cell > 3.25
                                and decision.reason_code == decide.FLOOR), (
                        "floor held with the cell clear, after %s: %s"
                        % (history, decision.reason))
                else:
                    under = [v for v in (pack, shunt)
                             if v is not None and v < 12.6]
                    assert not (decision.connected and under), (
                        "connected with a fallback under its bound and the "
                        "cell quiet, after %s: %s" % (history,
                                                      decision.reason))


def test_a_value_that_is_not_a_number_is_not_a_reading():
    """Every comparison against a NaN is false, so one arriving at the floor
    would look like a value clear of every bound and release a latched
    floor."""
    _, state = run(100.0, cell=3.10)
    decisions, _ = decide.decide(
        at(12), 1.0, True,
        {"bms": {"fields": {"cell_min_volts": float("nan"),
                            "state_of_charge_pct": 60.0},
                 "age_seconds": 1.0}},
        {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
        state, SUNS)
    assert not decisions["cameras"].connected


def test_an_infinite_value_is_not_a_reading():
    """Infinity sits clear of every bound in one direction and under every
    bound in the other, and neither is a measurement. Positive infinity
    must not release a latched floor; negative infinity must not latch
    one."""
    _, state = run(100.0, cell=3.10)
    decision, _ = run(100.0, cell=float("inf"), state=state)
    assert not decision.connected, "infinity released a latched floor"

    decision, _ = run(100.0, cell=float("-inf"))
    assert decision.connected, "negative infinity latched the floor"


def test_the_floor_reason_never_asserts_a_comparison_that_is_false():
    """Between the two bounds the value is not below the shedding one.
    Saying so would have an operator doubting the sensor."""
    _, state = run(100.0, cell=3.10)
    decision, _ = run(100.0, cell=3.20, state=state)
    assert not decision.connected
    assert "3.200 below" not in decision.reason
    assert "has not cleared the 3.250 restoring bound" in decision.reason


def test_a_cell_resting_on_the_shedding_bound_is_reported_as_not_yet_clear():
    """3.15 is not below 3.15. A latched floor holding there is between the
    bounds, and the reason has to say so rather than assert a comparison
    the dashboard contradicts."""
    _, state = run(100.0, cell=3.10)
    decision, _ = run(100.0, cell=3.15, state=state)
    assert not decision.connected
    assert "below" not in decision.reason
    assert "has not cleared the 3.250 restoring bound" in decision.reason


# -- stale readings ---------------------------------------------------------

def test_a_stale_reading_holds_the_latches_and_keeps_the_schedule_running():
    """What holds is the battery judgment, not the schedule.

    Freezing the commanded state instead would leave the cameras off all
    morning after a pack went quiet at eleven at night, and running all night
    after one went quiet at nine in the evening.
    """
    _, state = settle(45.0, now=at(12))
    assert state["cameras"]["latched"]["0"] is True

    stale = {"bms": {"fields": {"state_of_charge_pct": 45.0},
                     "age_seconds": 100_000.0}}
    for when, connected in ((at(12), True), (at(23), False), (at(8), True)):
        decisions, state = decide.decide(
            when, 0.0, True, stale,
            {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
            state, SUNS)
        assert decisions["cameras"].connected is connected, when
        assert state["cameras"]["latched"]["0"] is True, "a latch moved"


def test_a_stale_reading_is_not_read_as_zero():
    """Zero would latch every tier and shed the cameras on a quiet radio.

    Fed enough times to latch, because one pass counts one reading and could
    not latch a tier whatever it read.
    """
    stale = {"bms": {"fields": {"state_of_charge_pct": 45.0},
                     "age_seconds": 100_000.0}}
    state = {}
    for step in range(LADDER["enter_after_readings"] + 1):
        decisions, state = decide.decide(
            at(12), float(step), True, stale,
            {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC},
            state, SUNS)
    assert decisions["cameras"].connected
    assert decisions["cameras"].tier == 0


def test_a_missing_field_in_a_fresh_reading_is_an_absence_not_a_zero():
    readings = {"bms": {"fields": {"cell_min_volts": 3.3}, "age_seconds": 1.0}}
    decisions, _ = decide.decide(
        at(23), 0.0, True, readings,
        {"shedding_enabled": True, "loads": {}}, {"cameras": SPEC}, {}, SUNS)
    assert decisions["cameras"].connected, "a missing field shed the load"


# -- the clock --------------------------------------------------------------

def test_an_untrusted_clock_suspends_the_schedules_but_not_the_floor_tier():
    """Cameras run, which is also their de-energized state, so nothing
    special happens at the relay. The ten tier still applies because it
    needs no clock."""
    decision, _ = settle(45.0, now=at(23), clock_trusted=False)
    assert decision.connected
    assert decision.reason_code == decide.SCHEDULE_SUSPENDED

    decision, _ = settle(9.0, now=at(23), clock_trusted=False)
    assert not decision.connected, "the never tier needs no clock"


# -- overrides and switches -------------------------------------------------

def test_an_override_beats_the_tiers():
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": LATER}}}
    decision, _ = settle(9.0, switches=switches)
    assert decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_an_override_can_force_a_load_off():
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "off",
                                      "expires_epoch": LATER}}}
    decision, _ = run(100.0, switches=switches)
    assert not decision.connected


def test_an_expired_override_is_gone():
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": EARLIER}}}
    decision, _ = settle(9.0, switches=switches)
    assert not decision.connected, "an expired override still applied"


def test_an_override_with_no_expiry_is_treated_as_expired():
    """The dangerous one is the override somebody set during a hunt and
    forgot. The CLI refuses to write one without an expiry, and this is the
    second line of that defence."""
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on"}}}
    decision, _ = settle(9.0, switches=switches)
    assert not decision.connected


def test_a_force_that_is_neither_on_nor_off_is_no_override():
    """The switches file lives on the card and can be edited by hand. A
    force nobody recognises is ignored rather than read as off, which would
    shed a load nobody asked to shed, or as on, which would defeat the
    ladder. The ladder decides, and the reason is the ladder's."""
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "maybe",
                                      "expires_epoch": LATER}}}
    decision, _ = settle(9.0, switches=switches)
    assert not decision.connected
    assert decision.reason_code == decide.STATE_OF_CHARGE

    decision, _ = run(100.0, switches=switches)
    assert decision.connected
    assert decision.reason_code == decide.NONE


def test_while_the_clock_is_untrusted_force_off_applies_and_force_on_does_not():
    """An expiry cannot be judged against a clock that may be wrong. Both
    halves fail safe: a force-off saves power, and ignoring a force-on costs
    nothing because the load's default is already to run."""
    off = {"shedding_enabled": True,
           "loads": {"cameras": {"force": "off", "expires_epoch": EARLIER}}}
    decision, _ = run(100.0, switches=off, clock_trusted=False)
    assert not decision.connected

    on = {"shedding_enabled": True,
          "loads": {"cameras": {"force": "on", "expires_epoch": EARLIER}}}
    decision, _ = settle(9.0, switches=on, clock_trusted=False)
    assert not decision.connected, "a force-on was honoured on a bad clock"


def test_shedding_switched_off_stops_the_tiers():
    decision, _ = settle(9.0, switches={"shedding_enabled": False,
                                        "loads": {}})
    assert decision.connected
    assert decision.reason_code == decide.SHEDDING_DISABLED
    assert "shedding is switched off" in decision.reason


def test_switches_that_say_nothing_about_shedding_leave_it_enabled():
    """Shedding enabled is the state the system is in when nobody has
    touched it. A switches mapping that does not mention shedding means
    exactly that, and must not read as the switch somebody reaches for."""
    decision, _ = settle(9.0, switches={"loads": {}})
    assert not decision.connected
    assert decision.reason_code == decide.STATE_OF_CHARGE


# -- the timers -------------------------------------------------------------

def _shed_with_timers():
    """Get a load actually off with the shipped timings in force.

    The minimum run time holds it up at first, so this walks past that before
    returning. A test that skipped it would be asserting about a load that
    never left the on state.
    """
    decision, state = settle(9.0, spec=TIMED)
    assert decision.connected, "expected the minimum run time to hold it up"
    decision, state = run(9.0, mono=700.0, state=state, spec=TIMED)
    assert not decision.connected, "the minimum run time never expired"
    return state


def test_a_minimum_off_time_holds_a_load_down():
    """A recorder should not be cycled repeatedly."""
    state = _shed_with_timers()
    decision, _ = run(100.0, mono=760.0, state=state, spec=TIMED)
    assert not decision.connected
    assert "minimum off time" in decision.reason


def test_a_timer_hold_publishes_its_own_reason_code():
    """Without one the code describes the decision while the relay sits in
    the opposite state. An alert matching "nothing is wrong" would see a shed
    load, and one matching "shedding on state of charge" a powered one, and
    only the free text would explain either."""
    state = _shed_with_timers()
    decision, _ = run(100.0, mono=760.0, state=state, spec=TIMED)
    assert decision.reason_code == decide.HELD_BY_TIMER

    decision, state = settle(9.0, mono=0.0, spec=TIMED,
                             state=run(100.0, mono=0.0, spec=TIMED)[1])
    assert decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER


def test_a_timer_hold_says_how_long_it_will_hold():
    """The seconds in the reason are what somebody standing at the machine
    uses to decide whether to wait or to reach for a switch, so they are the
    time left on the timer rather than the time already served."""
    # Shed at 700 against a minimum off time of 1800, so at 760 there are
    # 1740 seconds left.
    state = _shed_with_timers()
    decision, _ = run(100.0, mono=760.0, state=state, spec=TIMED)
    assert "held for another 1740s" in decision.reason

    # Restored at 0 against a minimum run time of 600, and the tier latches
    # on its second reading at 61, so 539 seconds are left.
    _, state = run(100.0, mono=0.0, spec=TIMED)
    decision, _ = settle(9.0, mono=60.0, spec=TIMED, state=state)
    assert "held for another 539s" in decision.reason


def test_each_transition_restarts_the_clock_on_the_next_one():
    """Without resetting the stamp at a transition every later timer measures
    from boot, so the second change of mind passes instantly and the recorder
    cycles."""
    state = _shed_with_timers()
    decision, state = run(100.0, mono=9000.0, state=state, spec=TIMED)
    assert decision.connected, "the minimum off time never expired"
    # Two readings to latch the tier, both well inside the minimum run time
    # that started when the load was restored at 9000.
    for mono in (9060.0, 9061.0):
        decision, state = run(9.0, mono=mono, state=state, spec=TIMED)
    assert decision.connected, (
        "shed 61s after restoring, so the minimum run time was measured from "
        "boot rather than from the restore")
    assert "minimum run time" in decision.reason


def test_an_override_is_not_held_by_the_off_timer():
    """The guide says the cameras come on right now, and somebody is standing
    at the machine reading it.

    A control that appears to do nothing for half an hour reads as a broken
    control, and the next move is to pull the relay wire, which loses the
    fail-safe with it. One deliberate recorder cycle is the smaller cost.
    """
    state = _shed_with_timers()
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": LATER}}}
    decision, _ = run(9.0, mono=710.0, state=state, switches=switches,
                      spec=TIMED)
    assert decision.connected, decision.reason
    assert decision.reason_code == decide.OVERRIDE


def test_an_override_forcing_a_load_off_is_not_held_by_the_run_timer():
    """The same promise in the other direction. Somebody switching a load off
    by hand is usually doing it because something is wrong with the load."""
    decision, state = settle(60.0, spec=TIMED)
    assert decision.connected
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "off",
                                      "expires_epoch": LATER}}}
    decision, _ = run(60.0, mono=10.0, state=state, switches=switches,
                      spec=TIMED)
    assert not decision.connected, decision.reason
    assert decision.reason_code == decide.OVERRIDE


def test_switching_shedding_off_hands_a_load_back_immediately():
    """Which is the word the guide uses. This is the switch for the case
    where the ladder is shedding something it should not be, so making it
    wait is making the fault last longer."""
    state = _shed_with_timers()
    decision, _ = run(9.0, mono=710.0, state=state,
                      switches={"shedding_enabled": False, "loads": {}},
                      spec=TIMED)
    assert decision.connected, decision.reason
    assert decision.reason_code == decide.SHEDDING_DISABLED


def _held_by_the_off_timer_with_the_ladder_wanting_it_on():
    """Shed by a tier, then inside the window again, with the off timer still
    running.

    This is the state an operator's switch has to be able to reach through,
    and it is the state where the reason code does not mention them: the
    ladder permits the load, so the reason is the ladder's, and only the
    timer is holding it down.
    """
    state = {}
    for step in range(LADDER["enter_after_readings"]):
        decision, state = run(45.0, now=at(4, 30), mono=float(step),
                              spec=TIMED, state=state)
    decision, state = run(45.0, now=at(4, 40), mono=700.0, spec=TIMED,
                          state=state)
    assert not decision.connected, "expected the tier to have shed it"

    decision, _ = run(45.0, now=at(5, 1), mono=760.0, spec=TIMED,
                      state=dict(state))
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER
    return state


def test_switching_shedding_off_reaches_through_the_off_timer():
    """The switch has to work in the state an operator reaches for it.

    A load shed by a tier and then held down by the off timer is still a load
    shed by a tier as far as anybody standing at the machine is concerned,
    and the guide promises it comes back immediately. Keying the exemption on
    the reason code would miss this, because by now the reason belongs to the
    ladder, which permits the load, and only the timer disagrees.
    """
    state = _held_by_the_off_timer_with_the_ladder_wanting_it_on()
    decision, _ = run(45.0, now=at(5, 1), mono=760.0, spec=TIMED,
                      state=state,
                      switches={"shedding_enabled": False, "loads": {}})
    assert decision.connected, decision.reason
    assert decision.reason_code != decide.HELD_BY_TIMER


def test_an_override_reaches_through_the_off_timer_as_well():
    """The same state, the other control."""
    state = _held_by_the_off_timer_with_the_ladder_wanting_it_on()
    decision, _ = run(45.0, now=at(5, 1), mono=760.0, spec=TIMED,
                      state=state,
                      switches={"shedding_enabled": True,
                                "loads": {"cameras": {
                                    "force": "on",
                                    "expires_epoch": LATER}}})
    assert decision.connected, decision.reason
    assert decision.reason_code == decide.OVERRIDE


def test_shedding_switched_off_does_not_disturb_a_load_already_running():
    """The switch stops loads being shed. It is not an instruction to do
    anything to a load the ladder is happy with, and it must not report one
    either, or every dashboard reads as though an operator intervened."""
    decision, _ = settle(60.0, switches={"shedding_enabled": False,
                                         "loads": {}})
    assert decision.connected
    assert decision.reason_code == decide.NONE


def test_the_shedding_switch_does_not_reach_through_a_floor_shed():
    """The one place an operator's switch stops.

    A cell weak enough to sag under this load and recover without it crosses
    its floor bounds as fast as the load is reconnected, so the floor alone
    would cycle the recorder at the cell's own rate. The off timer is what
    bounds that. The shedding switch is also the thing most likely to be
    left off for weeks, so exempting it here is unbounded cycling with
    nobody watching.
    """
    spec = dict(TIMED, shed_ladder=LADDER)
    switches = {"shedding_enabled": False, "loads": {}}

    decision, state = run(90.0, cell=3.10, switches=switches, spec=spec)
    assert not decision.connected, "the floor must shed whatever the switch"
    assert decision.reason_code == decide.FLOOR

    # The cell recovers once the load is off it, which is the whole shape of
    # the problem.
    decision, state = run(90.0, cell=3.30, mono=120.0, state=state,
                          switches=switches, spec=spec)
    assert not decision.connected, (
        "the switch reached through the timer bounding floor cycling")
    assert decision.reason_code == decide.HELD_BY_TIMER
    assert "minimum off" in decision.reason

    # And it does come back, on the timer rather than never.
    decision, _ = run(90.0, cell=3.30, mono=3000.0, state=state,
                      switches=switches, spec=spec)
    assert decision.connected, decision.reason


def test_an_override_does_not_reach_through_a_floor_shed_either():
    """The same bound, the other control. An override cannot defeat a
    latched floor at all, and once the floor has released it waits out the
    timer that keeps a weak cell from cycling the recorder."""
    spec = dict(TIMED, shed_ladder=LADDER)
    switches = {"shedding_enabled": True,
                "loads": {"cameras": {"force": "on",
                                      "expires_epoch": LATER}}}

    decision, state = run(90.0, cell=3.10, switches=switches, spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR

    decision, _ = run(90.0, cell=3.30, mono=120.0, state=state,
                      switches=switches, spec=spec)
    assert not decision.connected, decision.reason
    assert decision.reason_code == decide.HELD_BY_TIMER


def test_the_switch_still_reaches_through_a_timer_after_a_tier_shed():
    """The distinction is between the two kinds of shed, not a retreat from
    the exemption. A tier shedding on state of charge has no hysteresis
    anything like a sagging cell's, and this is the case an operator
    actually reaches for the switch in."""
    state = _held_by_the_off_timer_with_the_ladder_wanting_it_on()
    decision, _ = run(45.0, now=at(5, 1), mono=760.0, spec=TIMED,
                      state=state,
                      switches={"shedding_enabled": False, "loads": {}})
    assert decision.connected, decision.reason


def test_which_rule_shed_a_load_is_forgotten_once_the_load_has_moved():
    """The bound on the operator's switch has to describe this shed, not an
    older one.

    A floor shed earlier in the day must not make a tier shed hours later
    behave as though the cell were weak. Nothing about the reading says
    which happened, so it is remembered in the state, and state remembered
    and not refreshed is state that goes stale: the switch would stop
    working for the rest of the boot, on the machine where somebody is
    standing there using it.
    """
    spec = dict(TIMED, shed_ladder=LADDER)

    # A floor shed, a recovery, and the off timer run out, so the load is
    # back up and the floor is long resolved.
    decision, state = run(90.0, cell=3.10, spec=spec)
    assert decision.reason_code == decide.FLOOR
    decision, state = run(90.0, cell=3.30, mono=120.0, state=state, spec=spec)
    assert decision.reason_code == decide.HELD_BY_TIMER
    decision, state = run(90.0, cell=3.30, mono=3000.0, state=state,
                          spec=spec)
    assert decision.connected

    # Now a tier sheds, for an entirely different reason, and its own run
    # timer expires.
    for step, mono in enumerate((3010.0, 3020.0)):
        decision, state = run(45.0, now=at(4, 30), mono=mono, state=state,
                              spec=spec)
    decision, state = run(45.0, now=at(4, 40), mono=4000.0, state=state,
                          spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.STATE_OF_CHARGE

    # The switch must work. This is a tier shed; the cell is fine.
    decision, _ = run(45.0, now=at(4, 40), mono=4010.0, state=state,
                      spec=spec,
                      switches={"shedding_enabled": False, "loads": {}})
    assert decision.connected, decision.reason


def test_a_floor_shed_that_hands_straight_into_a_tier_shed_still_binds():
    """A floor shed does not stop binding because a tier took over.

    The floor fires while a tier is latched and its schedule already forbids
    the load, so when the cell recovers the load does not move: it was off
    and it stays off, now on the tier's account. The pass that changes
    nothing deliberately leaves the record of which rule shed it alone,
    because the timer it belongs to is still measuring the same unbroken off
    period, and the cell was weak a hundred seconds ago.

    This is the history that separates the two, and both answers pass every
    other test here: refreshing the record on a pass where nothing moved
    would hand the load back inside the floor's own off time.
    """
    spec = dict(TIMED, shed_ladder=LADDER)

    def pass_through(state, cell, mono, shedding=True):
        return decide.decide(
            at(4, 30), mono, True, reading(45.0, cell),
            {"shedding_enabled": shedding, "loads": {}},
            {"cameras": spec}, state, SUNS)

    decisions, state = pass_through({}, 3.10, 10.0)
    assert decisions["cameras"].reason_code == decide.FLOOR

    # The cell recovers. The tier still forbids the load, so nothing moves.
    decisions, state = pass_through(state, 3.30, 120.0)
    assert not decisions["cameras"].connected
    assert decisions["cameras"].reason_code == decide.STATE_OF_CHARGE

    decisions, _ = pass_through(state, 3.30, 130.0, shedding=False)
    assert not decisions["cameras"].connected, (
        "the switch handed the load back inside the floor's own off time")
    assert decisions["cameras"].reason_code == decide.HELD_BY_TIMER


def test_the_ladder_itself_is_still_held_by_the_timers():
    """The exemptions are for the floor and for a person, not a loophole that
    lets the ladder cycle a recorder as a battery wavers on a threshold."""
    state = _shed_with_timers()
    decision, _ = run(60.0, mono=710.0, state=state, spec=TIMED)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER


def test_a_minimum_off_time_expires():
    state = _shed_with_timers()
    decision, _ = run(100.0, mono=9000.0, state=state, spec=TIMED)
    assert decision.connected


def test_a_minimum_run_time_holds_a_load_up():
    _, state = run(100.0, mono=0.0, spec=TIMED)
    decision, _ = settle(9.0, mono=60.0, spec=TIMED, state=state)
    assert decision.connected
    assert "minimum run time" in decision.reason


# -- what is published ------------------------------------------------------

def test_each_reason_code_is_the_number_the_operating_guide_promises():
    """The codes are published as numbers so an alert can match without
    parsing text, and the operating guide prints the table. Each one is a
    promise, so each is pinned here as the literal rather than through the
    constant: a comparison against the constant would hold whatever value
    the constant took, including one that collided with its neighbour.
    """
    assert decide.NONE == 0
    assert decide.STATE_OF_CHARGE == 1
    assert decide.FLOOR == 2
    assert decide.HOLDING_STALE == 3
    assert decide.OVERRIDE == 4
    assert decide.SHEDDING_DISABLED == 5
    assert decide.SCHEDULE_SUSPENDED == 6
    assert decide.NO_READING == 7
    assert decide.THERMAL == 8
    assert decide.REFUSED == 9
    assert decide.HELD_BY_TIMER == 10


# -- types this does not drive ----------------------------------------------

def test_a_load_type_this_does_not_drive_is_refused_rather_than_ignored():
    """A load nobody drives and nobody mentions is indistinguishable from one
    that is working."""
    decisions, _ = decide.decide(
        at(12), 0.0, True, reading(50.0),
        {"shedding_enabled": True, "loads": {}},
        {"irrigation": {"type": "hot_tub", "min_run": 0.0,
                        "min_off": 0.0}},
        {}, SUNS)
    assert not decisions["irrigation"].connected
    assert decisions["irrigation"].reason_code == decide.REFUSED
    assert "does not drive it" in decisions["irrigation"].reason
    # Nothing is latched for a load nothing judges, and the published shed
    # level says so.
    assert decisions["irrigation"].tier == 0


# -- the CPU fan ------------------------------------------------------------

FAN = {"type": "cpu_fan", "min_run": 0.0, "min_off": 0.0,
       "source": {"device": "host", "field": "cpu_temp_f"},
       "stale_after": 120.0, "run_above_f": 165.0, "stop_below_f": 145.0}


def fan(temp=None, age=1.0, state=None, switches=None, spec=None, mono=0.0,
        clock_trusted=True):
    """One pass of the whole decision for a single CPU fan."""
    fields = {} if temp is None else {"cpu_temp_f": temp}
    decisions, new_state = decide.decide(
        at(12), mono, clock_trusted,
        {"host": {"fields": fields, "age_seconds": age}},
        switches or {"shedding_enabled": True, "loads": {}},
        {"cpu_fan": spec or FAN}, state or {}, SUNS)
    return decisions["cpu_fan"], new_state


@pytest.mark.parametrize("temp,running", [(165.0, True), (180.0, True),
                                          (145.0, False), (120.0, False)])
def test_the_fan_runs_at_its_upper_bound_and_stops_at_its_lower(temp,
                                                                running):
    decision, _ = fan(temp)
    assert decision.connected is running
    assert decision.reason_code == decide.THERMAL
    assert decision.decided_on == temp


def test_between_the_bounds_a_running_fan_keeps_running():
    _, state = fan(170.0)
    decision, _ = fan(155.0, state=state)
    assert decision.connected


def test_between_the_bounds_a_stopped_fan_stays_stopped():
    _, state = fan(140.0)
    decision, _ = fan(155.0, state=state)
    assert not decision.connected


def test_between_the_bounds_with_nothing_before_it_the_fan_stays_off():
    decision, _ = fan(155.0)
    assert not decision.connected


@pytest.mark.parametrize("temp,age", [(None, 1.0), (180.0, 121.0),
                                      (float("nan"), 1.0)])
def test_a_fan_that_has_had_a_reading_runs_without_a_fresh_one(temp, age):
    _, state = fan(120.0)
    decision, _ = fan(temp, age=age, state=state)
    assert decision.connected
    assert decision.reason_code == decide.NO_READING
    assert decision.decided_on is None


@pytest.mark.parametrize("temp,age", [(None, 1.0), (180.0, 121.0)])
def test_a_fan_that_has_never_had_a_reading_stays_off(temp, age):
    """The state the pin is already in. Deciding on would start the run
    timer on a drive that never went out, and the first cold reading would
    then be held on by it."""
    decision, _ = fan(temp, age=age)
    assert not decision.connected
    assert decision.reason_code == decide.NO_READING
    assert decision.decided_on is None


def test_a_fan_that_ran_without_a_reading_keeps_running_inside_the_band():
    _, state = fan(120.0)
    _, state = fan(None, state=state)
    decision, _ = fan(155.0, state=state)
    assert decision.connected


def test_a_cold_first_reading_after_a_start_with_none_is_not_held_on():
    timed = dict(FAN, min_run=120.0, min_off=120.0)
    _, state = fan(None, spec=timed, mono=0.0)
    decision, _ = fan(100.0, spec=timed, state=state, mono=30.0)
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL


@pytest.mark.parametrize("force,running", [("off", False), ("on", True)])
def test_an_operator_override_forces_the_fan(force, running):
    switches = {"shedding_enabled": True,
                "loads": {"cpu_fan": {"force": force,
                                      "expires_epoch": LATER}}}
    decision, _ = fan(155.0, switches=switches)
    assert decision.connected is running
    assert decision.reason_code == decide.OVERRIDE


def test_the_shedding_switch_does_not_run_the_fan():
    decision, _ = fan(120.0, switches={"shedding_enabled": False,
                                       "loads": {}})
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL


def test_the_minimum_run_time_holds_the_fan_on():
    timed = dict(FAN, min_run=120.0)
    _, state = fan(170.0, spec=timed, mono=0.0)
    decision, state = fan(140.0, spec=timed, state=state, mono=60.0)
    assert decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER
    decision, _ = fan(140.0, spec=timed, state=state, mono=121.0)
    assert not decision.connected


def test_exactly_the_lower_bound_stops_a_running_fan():
    _, state = fan(170.0)
    decision, _ = fan(145.0, state=state)
    assert not decision.connected


def test_a_hot_first_reading_after_a_start_with_none_runs_the_fan_at_once():
    timed = dict(FAN, min_run=120.0, min_off=120.0)
    _, state = fan(None, spec=timed, mono=0.0)
    decision, _ = fan(170.0, spec=timed, state=state, mono=30.0)
    assert decision.connected
    assert decision.reason_code == decide.THERMAL


def test_an_override_before_the_first_reading_starts_no_timer():
    """Nothing reaches the pin before a reading informs a decision, so an
    override that comes and goes in that time has moved nothing, and the
    first cold reading is not held on by it."""
    timed = dict(FAN, min_run=120.0, min_off=120.0)
    forced = {"shedding_enabled": True,
              "loads": {"cpu_fan": {"force": "on", "expires_epoch": LATER}}}
    _, state = fan(None, spec=timed, switches=forced, mono=0.0)
    decision, _ = fan(100.0, spec=timed, state=state, mono=30.0)
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL


def test_a_fan_pin_driven_before_its_first_recorded_reading_is_timed():
    """A relay fault can save the pins a pass drove without the rest of the
    pass. The fan then restarts with its pin driven and no reading on
    record, and the off it is driven to must still be held by the minimum
    off time."""
    timed = dict(FAN, min_run=120.0, min_off=120.0)
    _, state = fan(None, spec=timed, mono=0.0,
                   state={"cpu_fan": {"applied": True, "level": True}})
    decision, _ = fan(170.0, spec=timed, state=state, mono=20.0)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER


# -- the vent fan ------------------------------------------------------------

VENT = {"type": "vent_fan", "min_run": 0.0, "min_off": 0.0,
        "inside": {"device": "box", "field": "temp"},
        "outside": {"device": "outdoor_temp", "field": "temp"},
        "stale_after": 600.0,
        "inside_above_f": 80.0, "inside_below_f": 77.0,
        "outside_cooler_by_f": 10.0, "outside_cooler_by_less_than_f": 6.0,
        "outside_below_f": None, "run_dwell": 120.0, "stop_dwell": 300.0}


def vent(inside=None, outside=None, state=None, mono=0.0, spec=None,
         switches=None, age=1.0):
    readings = {
        "box": {"fields": {} if inside is None else {"temp": inside},
                "age_seconds": age},
        "outdoor_temp": {"fields": {} if outside is None else {"temp": outside},
                         "age_seconds": age},
    }
    decisions, new_state = decide.decide(
        at(12), mono, True, readings,
        switches or {"shedding_enabled": True, "loads": {}},
        {"vent_fan": spec or VENT}, state or {}, SUNS)
    return decisions["vent_fan"], new_state


def vent_running():
    """A vent fan past its dwell and running."""
    _, state = vent(85.0, 60.0, mono=0.0)
    decision, state = vent(85.0, 60.0, state=state, mono=120.0)
    assert decision.connected
    return state


def test_a_warm_blind_with_cooler_air_outside_waits_out_the_dwell_then_runs():
    decision, state = vent(85.0, 70.0, mono=0.0)
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL
    decision, state = vent(85.0, 70.0, state=state, mono=119.0)
    assert not decision.connected
    decision, _ = vent(85.0, 70.0, state=state, mono=120.0)
    assert decision.connected
    assert decision.decided_on == 85.0


def test_outside_air_that_is_not_cooler_never_runs_the_fan():
    _, state = vent(85.0, 84.0, mono=0.0)
    decision, _ = vent(85.0, 84.0, state=state, mono=10000.0)
    assert not decision.connected


def test_a_cool_blind_never_runs_the_fan():
    _, state = vent(75.0, 40.0, mono=0.0)
    decision, _ = vent(75.0, 40.0, state=state, mono=10000.0)
    assert not decision.connected


def test_a_condition_that_lapses_restarts_the_run_dwell():
    _, state = vent(85.0, 70.0, mono=0.0)
    _, state = vent(78.0, 70.0, state=state, mono=60.0)
    _, state = vent(85.0, 70.0, state=state, mono=120.0)
    decision, _ = vent(85.0, 70.0, state=state, mono=180.0)
    assert not decision.connected
    decision, _ = vent(85.0, 70.0, state=state, mono=240.0)
    assert decision.connected


@pytest.mark.parametrize("inside,outside", [
    (77.0, 60.0),    # the blind has cooled
    (85.0, 79.0),    # the outside air no longer helps
])
def test_a_running_fan_stops_after_its_dwell_when_either_condition_fails(
        inside, outside):
    state = vent_running()
    decision, state = vent(inside, outside, state=state, mono=1000.0)
    assert decision.connected
    decision, state = vent(inside, outside, state=state, mono=1299.0)
    assert decision.connected
    decision, _ = vent(inside, outside, state=state, mono=1300.0)
    assert not decision.connected


def test_between_its_conditions_a_running_fan_keeps_running():
    state = vent_running()
    decision, _ = vent(78.0, 70.0, state=state, mono=100000.0)
    assert decision.connected


def test_between_its_conditions_a_stopped_fan_stays_stopped():
    _, state = vent(78.0, 70.0, mono=0.0)
    decision, _ = vent(78.0, 70.0, state=state, mono=100000.0)
    assert not decision.connected


def test_a_set_outside_floor_stops_the_fan():
    spec = dict(VENT, outside_below_f=50.0)
    _, state = vent(85.0, 60.0, spec=spec, mono=0.0)
    _, state = vent(85.0, 60.0, state=state, spec=spec, mono=120.0)
    _, state = vent(85.0, 50.0, state=state, spec=spec, mono=200.0)
    decision, _ = vent(85.0, 50.0, state=state, spec=spec, mono=500.0)
    assert not decision.connected


def test_with_no_floor_cold_air_outside_does_not_stop_the_fan():
    state = vent_running()
    decision, _ = vent(85.0, 10.0, state=state, mono=100000.0)
    assert decision.connected


@pytest.mark.parametrize("inside,outside", [(None, 60.0), (85.0, None),
                                            (None, None)])
def test_a_missing_temperature_stops_a_running_fan(inside, outside):
    state = vent_running()
    decision, _ = vent(inside, outside, state=state, mono=1000.0)
    assert not decision.connected
    assert decision.reason_code == decide.NO_READING
    assert decision.decided_on is None


def test_a_stale_temperature_stops_a_running_fan():
    state = vent_running()
    decision, _ = vent(85.0, 60.0, state=state, mono=1000.0, age=601.0)
    assert not decision.connected


def test_a_fan_with_no_readings_yet_starts_no_timer():
    _, state = vent(mono=0.0)
    assert "ran_since" not in state and "off_since" not in state
    assert not state.get("applied")


def test_the_minimum_run_holds_a_fan_on_when_its_dwell_has_passed():
    spec = dict(VENT, min_run=600.0, run_dwell=0.0, stop_dwell=0.0)
    _, state = vent(85.0, 60.0, spec=spec, mono=0.0)
    decision, state = vent(70.0, 60.0, state=state, spec=spec, mono=100.0)
    assert decision.connected
    decision, _ = vent(70.0, 60.0, state=state, spec=spec, mono=601.0)
    assert not decision.connected


def test_an_override_runs_a_vent_fan_on_a_cool_day():
    decision, _ = vent(70.0, 60.0, switches={
        "shedding_enabled": True,
        "loads": {"vent_fan": {"force": "on", "expires_epoch": LATER}}})
    assert decision.connected


def test_turning_shedding_off_does_not_run_a_vent_fan():
    decision, _ = vent(70.0, 60.0,
                       switches={"shedding_enabled": False, "loads": {}})
    assert not decision.connected


def test_a_wish_to_run_held_by_the_minimum_off_lapses_with_its_condition():
    spec = dict(VENT, min_off=300.0)
    _, state = vent(85.0, 60.0, spec=spec, mono=0.0)
    decision, state = vent(85.0, 60.0, state=state, spec=spec, mono=120.0)
    assert not decision.connected
    decision, _ = vent(70.0, 60.0, state=state, spec=spec, mono=400.0)
    assert not decision.connected


# -- battery heating ---------------------------------------------------------

#: Dark, in June terms: sunrise is 06:10, so 05:00 is inside a two hour lead.
DAWN = datetime.datetime(2026, 6, 21, 5, 0, tzinfo=ZONE)
NOON = datetime.datetime(2026, 6, 21, 12, 0, tzinfo=ZONE)

PREHEAT = {
    "lead": 2 * HOUR,
    "soc_sources": [{"device": "pack1", "field": "state_of_charge_pct"},
                    {"device": "pack2", "field": "state_of_charge_pct"}],
    "soc_stale_after": 600.0,
    "soc_above_pct": 40.0,
    "forecast_source": {"device": "forecast", "field": "shortwave_wm2"},
    "forecast_above_wm2": 150.0,
    "forecast_stale_after": 64800.0,
}

#: No dwell or timer of any kind, which most tests want. Each is exercised on
#: its own further down.
HEATER = {
    "type": "battery_heating", "min_run": 0.0, "min_off": 0.0,
    "on_stale_data": "fallback",
    "sources": [{"device": "pack1", "field": "temp_1"},
                {"device": "pack1", "field": "temp_2"},
                {"device": "pack2", "field": "temp_1"},
                {"device": "pack2", "field": "temp_2"}],
    "stale_after": 600.0,
    "max_disagreement_f": 15.0,
    "coldest_below_f": 41.0,
    "coldest_above_f": 50.0,
    "any_sensor_above_f": 104.0,
    "heat_dwell": 0.0,
    "stop_dwell": 0.0,
    "production": {"source": {"device": "inverter", "field": "pv_volts"},
                   "above_volts": 80.0, "stale_after": 600.0},
    "max_run_per_day": 6 * 3600.0,
    "cooldown": 0.0,
    "preheat": PREHEAT,
}

SWITCHES_CLEAR = {"shedding_enabled": True, "loads": {}}


def heat_world(temps=(35.0, 35.0, 35.0, 35.0), volts=100.0, soc=(60.0, 60.0),
               wm2=300.0, temp_age=1.0, volts_age=1.0, wm2_age=1.0):
    """What the collectors have published. None leaves a field out."""
    def fields(**values):
        return {k: v for k, v in values.items() if v is not None}
    return {
        "pack1": {"fields": fields(temp_1=temps[0], temp_2=temps[1],
                                   state_of_charge_pct=soc[0]),
                  "age_seconds": temp_age},
        "pack2": {"fields": fields(temp_1=temps[2], temp_2=temps[3],
                                   state_of_charge_pct=soc[1]),
                  "age_seconds": temp_age},
        "inverter": {"fields": fields(pv_volts=volts),
                     "age_seconds": volts_age},
        "forecast": {"fields": fields(shortwave_wm2=wm2),
                     "age_seconds": wm2_age},
    }


def about_the_next_morning(world, when, suns):
    """A forecast that says which morning it is about, unless a test says."""
    fields = (world.get("forecast") or {}).get("fields") or {}
    if "shortwave_wm2" in fields and "sunrise_epoch" not in fields:
        ahead = [day["sunrise"] for day in suns if day["sunrise"] > when]
        if ahead:
            fields["sunrise_epoch"] = min(ahead).timestamp()
    return world


def heater(world=None, state=None, mono=0.0, when=NOON, trusted=True,
           switches=None, spec=None, suns=None):
    world = about_the_next_morning(heat_world() if world is None else world,
                                   when, SUNS if suns is None else suns)
    decisions, new_state = decide.decide(
        when, mono, trusted, world,
        switches or SWITCHES_CLEAR, {"heat": spec or HEATER},
        {"heat": state} if state else {},
        SUNS if suns is None else suns)
    return decisions["heat"], new_state["heat"]


def heating(**kwargs):
    """A heater that the rules have turned on, and its state."""
    decision, state = heater(**kwargs)
    assert decision.connected
    return state


UNREADABLE = (None, None, None, None)
DARK = 17.0


def forced(force, expires=NOON.timestamp() + 3600.0):
    return {"shedding_enabled": True,
            "loads": {"heat": {"force": force, "expires_epoch": expires}}}


# ... the hard stop

def test_a_fresh_sensor_at_the_hard_stop_turns_the_heat_off():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 104.0)))
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL
    assert "104.0" in decision.reason
    assert decision.decided_on == 104.0


def test_a_sensor_just_under_the_hard_stop_does_not_trip_it():
    decision, _ = heater(heat_world(temps=(103.9,) * 4))
    assert "hard stop" not in decision.reason


def test_the_hard_stop_gets_past_the_minimum_run_time_and_the_stop_dwell():
    spec = dict(HEATER, min_run=3600.0, stop_dwell=3600.0)
    state = heating(spec=spec)
    decision, state = heater(heat_world(temps=(35.0, 35.0, 35.0, 110.0)),
                             state=state, mono=30.0, spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL
    assert state["commanded"] is False


def test_the_hard_stop_is_not_overridden_by_preheat():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 104.0), volts=DARK),
                         when=DAWN)
    assert not decision.connected
    assert "preheat" not in decision.reason


def test_the_hard_stop_is_not_overridden_by_the_fallback_when_sensors_disagree():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 120.0)))
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL


def test_an_operator_force_on_does_not_defeat_the_hard_stop_and_is_told_so():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 104.0)),
                         switches=forced("on"))
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL
    assert "force" in decision.reason


def test_a_force_on_takes_effect_again_once_the_hard_stop_clears():
    _, state = heater(heat_world(temps=(35.0, 35.0, 35.0, 104.0)),
                      switches=forced("on"))
    decision, _ = heater(heat_world(temps=(60.0,) * 4), state=state, mono=30.0,
                         switches=forced("on"))
    assert decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_the_hard_stop_holds_after_the_hot_sensor_goes_quiet():
    _, state = heater(heat_world(temps=(35.0, 35.0, 110.0, 35.0)))
    assert state["hot_sensors"] == ["pack2.temp_1"]
    quiet = heat_world(temps=(35.0, 35.0, None, 35.0))
    decision, state = heater(quiet, state=state, mono=100000.0)
    assert not decision.connected
    assert "pack2.temp_1" in decision.reason
    assert state["hard_stop"]


def test_the_hard_stop_holds_with_every_sensor_gone_and_the_sun_up():
    _, state = heater(heat_world(temps=(35.0, 35.0, 110.0, 35.0)))
    decision, _ = heater(heat_world(temps=UNREADABLE), state=state,
                         mono=100000.0)
    assert not decision.connected


def test_the_hard_stop_lets_go_once_the_hot_sensor_reads_below_the_limit():
    _, state = heater(heat_world(temps=(35.0, 35.0, 110.0, 35.0)))
    _, state = heater(heat_world(), state=state, mono=100.0)
    assert state["hot_sensors"] == []
    assert not state.get("hard_stop")


def test_another_sensor_reading_cool_does_not_release_the_hard_stop():
    _, state = heater(heat_world(temps=(35.0, 35.0, 110.0, 35.0)))
    decision, state = heater(heat_world(temps=(35.0, 35.0, None, 35.0)),
                             state=state, mono=100.0)
    assert state["hot_sensors"] == ["pack2.temp_1"]


def test_an_operator_cannot_force_past_a_held_hard_stop():
    _, state = heater(heat_world(temps=(35.0, 35.0, 110.0, 35.0)))
    decision, _ = heater(heat_world(temps=(35.0, 35.0, None, 35.0)),
                         state=state, mono=100.0, switches=forced("on"))
    assert not decision.connected


def test_the_daily_cap_ends_a_run_past_the_stop_dwell_and_minimum_run():
    spec = dict(HEATER, min_run=7200.0, max_run_per_day=3600.0, heat_dwell=0.0)
    decision, state = heater(spec=spec, mono=0.0)
    assert decision.connected
    for mono in range(60, 3600, 60):
        decision, state = heater(spec=spec, state=state, mono=float(mono))
        assert decision.connected
    decision, state = heater(heat_world(volts=DARK), spec=spec, state=state,
                             mono=3600.0)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER


def test_time_the_controller_was_down_does_not_count_against_the_cap():
    spec = dict(HEATER, max_run_per_day=3600.0, heat_dwell=0.0)
    decision, state = heater(spec=spec, mono=0.0)
    decision, state = heater(spec=spec, state=state, mono=60.0)
    decision, state = heater(spec=spec, state=dict(state, restarted=True),
                             mono=3000.0)
    assert decision.connected
    assert state["runs"] == [[0.0, 60.0], [3000.0, 3000.0]]
    assert "restarted" not in state


def test_a_long_loop_interval_counts_the_whole_run_against_the_cap():
    spec = dict(HEATER, max_run_per_day=3600.0, heat_dwell=0.0)
    decision, state = heater(spec=spec, mono=0.0)
    assert decision.connected
    decision, state = heater(spec=spec, state=state, mono=1800.0)
    assert decision.connected
    decision, _ = heater(spec=spec, state=state, mono=3600.0)
    assert not decision.connected


def test_a_restart_after_a_run_starts_keeps_counting_from_the_restart():
    spec = dict(HEATER, max_run_per_day=3600.0, heat_dwell=0.0)
    _, state = heater(spec=spec, mono=0.0)
    _, state = heater(spec=spec, state=dict(state, restarted=True), mono=1000.0)
    _, state = heater(spec=spec, state=state, mono=1500.0)
    assert state["runs"][-1] == [1000.0, 1500.0]


def test_a_forecast_about_a_different_morning_stops_preheat():
    world = heat_world(volts=DARK)
    world["forecast"]["fields"]["sunrise_epoch"] = (
        SUNS[1]["sunrise"].timestamp() - 86400.0)
    decision, state = heater(world, when=SUNS[1]["sunrise"]
                             - datetime.timedelta(minutes=30), mono=0.0)
    assert not decision.connected
    assert "different morning" in decision.reason


def test_a_forecast_that_does_not_say_which_morning_stops_preheat():
    world = heat_world(volts=DARK)
    world["forecast"]["fields"]["sunrise_epoch"] = None
    decision, _ = heater(world, when=SUNS[1]["sunrise"]
                         - datetime.timedelta(minutes=30), mono=0.0)
    assert not decision.connected


def test_a_stale_sensor_cannot_trip_the_hard_stop():
    world = heat_world(temps=(35.0, 35.0, 110.0, 110.0))
    world["pack2"]["age_seconds"] = 601.0
    decision, _ = heater(world)
    assert decision.connected


# ... ordinary heat

def test_a_cold_pack_with_the_sun_up_heats():
    decision, _ = heater()
    assert decision.connected
    assert decision.reason_code == decide.THERMAL
    assert decision.decided_on == 35.0
    assert "35.0" in decision.reason and "100.0" in decision.reason


def test_the_coldest_sensor_is_the_one_that_decides():
    decision, _ = heater(heat_world(temps=(50.0, 49.0, 41.0, 45.0)))
    assert decision.connected
    assert decision.decided_on == 41.0


def test_a_pack_at_the_lower_bound_counts_as_cold_and_just_above_does_not():
    assert heater(heat_world(temps=(41.0,) * 4))[0].connected
    assert not heater(heat_world(temps=(41.1,) * 4))[0].connected


def test_panel_volts_at_the_threshold_do_not_count_as_production():
    assert not heater(heat_world(volts=80.0), when=NOON)[0].connected
    assert heater(heat_world(volts=80.1), when=NOON)[0].connected


def test_a_cold_pack_in_the_dark_stays_off_and_says_production_stopped_it():
    decision, _ = heater(heat_world(volts=DARK))
    assert not decision.connected
    assert "pv_volts" in decision.reason
    assert decision.reason_code == decide.THERMAL


def test_stale_production_with_good_cold_temperatures_heats_on_temperature_alone():
    decision, _ = heater(heat_world(volts_age=601.0))
    assert decision.connected
    assert decision.reason_code == decide.NO_READING
    assert "pv_volts" in decision.reason


def test_it_stops_at_the_upper_bound():
    state = heating()
    decision, _ = heater(heat_world(temps=(50.0,) * 4), state=state, mono=30.0)
    assert not decision.connected
    assert decision.reason_code == decide.THERMAL


def test_between_the_bounds_a_running_heater_keeps_running():
    state = heating()
    decision, _ = heater(heat_world(temps=(45.0,) * 4), state=state, mono=30.0)
    assert decision.connected
    assert "on" in decision.reason


def test_between_the_bounds_a_stopped_heater_stays_stopped():
    decision, _ = heater(heat_world(temps=(45.0,) * 4))
    assert not decision.connected


def test_a_running_heater_stops_when_the_sun_goes_even_between_the_bounds():
    state = heating()
    decision, _ = heater(heat_world(temps=(45.0,) * 4, volts=DARK), state=state,
                         mono=30.0)
    assert not decision.connected


def test_a_stale_sensor_is_left_out_of_the_coldest():
    world = heat_world(temps=(60.0, 60.0, 20.0, 20.0))
    world["pack2"]["age_seconds"] = 601.0
    decision, _ = heater(world)
    assert decision.decided_on == 60.0
    assert not decision.connected


def test_heat_waits_out_its_dwell():
    spec = dict(HEATER, heat_dwell=300.0)
    decision, state = heater(spec=spec)
    assert not decision.connected
    assert "dwell" in decision.reason
    decision, state = heater(state=state, mono=299.0, spec=spec)
    assert not decision.connected
    decision, _ = heater(state=state, mono=300.0, spec=spec)
    assert decision.connected


def test_a_stop_waits_out_its_dwell():
    spec = dict(HEATER, stop_dwell=300.0)
    state = heating(spec=spec)
    warm = heat_world(temps=(55.0,) * 4)
    decision, state = heater(warm, state=state, mono=10.0, spec=spec)
    assert decision.connected
    assert "dwell" in decision.reason
    decision, state = heater(warm, state=state, mono=309.0, spec=spec)
    assert decision.connected
    decision, _ = heater(warm, state=state, mono=310.0, spec=spec)
    assert not decision.connected


def test_a_dwell_starts_again_when_its_condition_lapses():
    spec = dict(HEATER, heat_dwell=300.0)
    _, state = heater(spec=spec)
    _, state = heater(heat_world(volts=DARK), state=state, mono=200.0, spec=spec)
    decision, state = heater(state=state, mono=400.0, spec=spec)
    assert not decision.connected
    decision, _ = heater(state=state, mono=700.0, spec=spec)
    assert decision.connected


def test_a_wish_held_by_the_minimum_off_time_has_not_happened():
    """The dwell compares against what was commanded. If it compared against
    what was last wished, a heater held off by the timer would count as on,
    and a pack that warmed meanwhile would be heated when the timer let go."""
    spec = dict(HEATER, min_off=900.0)
    _, state = heater(heat_world(temps=(60.0,) * 4), spec=spec)
    decision, state = heater(state=state, mono=100.0, spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER
    decision, state = heater(heat_world(temps=(45.0,) * 4), state=state,
                             mono=1000.0, spec=spec)
    assert not decision.connected


def test_the_minimum_off_time_holds_a_start():
    spec = dict(HEATER, min_off=900.0)
    state = heating(spec=spec)
    _, state = heater(heat_world(temps=(60.0,) * 4), state=state, mono=10.0,
                      spec=spec)
    decision, state = heater(state=state, mono=20.0, spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER
    decision, _ = heater(state=state, mono=910.0, spec=spec)
    assert decision.connected


# ... preheat

def test_a_cold_dark_morning_with_sun_coming_preheats_without_production():
    decision, _ = heater(heat_world(volts=DARK), when=DAWN)
    assert decision.connected
    assert decision.reason_code == decide.THERMAL
    assert "preheat" in decision.reason


def test_preheat_needs_no_production_reading_at_all():
    assert heater(heat_world(volts=None), when=DAWN)[0].connected
    assert heater(heat_world(volts_age=601.0), when=DAWN)[0].connected


@pytest.mark.parametrize("when,inside", [
    (SUNRISE - 2 * HOUR - datetime.timedelta(seconds=1), False),
    (SUNRISE - 2 * HOUR, True),
    (SUNRISE - datetime.timedelta(seconds=1), True),
    (SUNRISE, False),
])
def test_preheat_runs_only_inside_the_lead_before_sunrise(when, inside):
    decision, _ = heater(heat_world(volts=DARK), when=when)
    assert decision.connected is inside
    if not inside:
        assert "window" in decision.reason


def test_a_lead_reaching_back_across_midnight_still_counts():
    spec = dict(HEATER, preheat=dict(PREHEAT, lead=8 * HOUR))
    late_evening = datetime.datetime(2026, 6, 20, 23, 30, tzinfo=ZONE)
    decision, _ = heater(heat_world(volts=DARK), spec=spec, when=late_evening)
    assert decision.connected


def test_a_running_preheat_keeps_going_between_the_bounds():
    state = heating(world=heat_world(volts=DARK), when=DAWN)
    decision, _ = heater(heat_world(temps=(45.0,) * 4, volts=DARK), state=state,
                         mono=30.0, when=DAWN)
    assert decision.connected


def test_a_stopped_heater_does_not_preheat_between_the_bounds():
    decision, _ = heater(heat_world(temps=(45.0,) * 4, volts=DARK), when=DAWN)
    assert not decision.connected


def test_a_running_preheat_stops_at_the_upper_bound():
    state = heating(world=heat_world(volts=DARK), when=DAWN)
    decision, _ = heater(heat_world(temps=(50.0,) * 4, volts=DARK), state=state,
                         mono=30.0, when=DAWN)
    assert not decision.connected


def test_after_sunrise_the_ordinary_rule_takes_over():
    state = heating(world=heat_world(volts=DARK), when=DAWN)
    decision, state = heater(heat_world(volts=DARK), state=state, mono=30.0,
                             when=SUNRISE)
    assert not decision.connected
    state = heating(world=heat_world(volts=100.0), state=state, mono=60.0,
                    when=SUNRISE)


def test_low_charge_stops_preheat_and_says_so():
    decision, _ = heater(heat_world(volts=DARK, soc=(60.0, 40.0)), when=DAWN)
    assert not decision.connected
    assert "charge" in decision.reason and "40.0" in decision.reason
    assert heater(heat_world(volts=DARK, soc=(60.0, 40.1)),
                  when=DAWN)[0].connected


def test_the_lowest_charge_decides_whichever_pack_holds_it():
    assert not heater(heat_world(volts=DARK, soc=(30.0, 60.0)),
                      when=DAWN)[0].connected
    assert not heater(heat_world(volts=DARK, soc=(60.0, 30.0)),
                      when=DAWN)[0].connected


def test_one_stale_charge_reading_stops_preheat():
    world = heat_world(volts=DARK)
    world["pack2"]["fields"].pop("state_of_charge_pct")
    decision, _ = heater(world, when=DAWN)
    assert not decision.connected
    assert "pack2" in decision.reason


def test_a_charge_reading_older_than_its_own_limit_stops_preheat():
    spec = dict(HEATER, preheat=dict(PREHEAT, soc_stale_after=60.0))
    decision, _ = heater(heat_world(volts=DARK, temp_age=61.0), when=DAWN,
                         spec=spec)
    assert not decision.connected
    assert "charge" in decision.reason


def test_a_missing_forecast_stops_preheat():
    decision, _ = heater(heat_world(volts=DARK, wm2=None), when=DAWN)
    assert not decision.connected
    assert "forecast" in decision.reason


def test_a_stale_forecast_stops_preheat():
    decision, _ = heater(heat_world(volts=DARK, wm2_age=64801.0), when=DAWN)
    assert not decision.connected
    assert "forecast" in decision.reason
    assert heater(heat_world(volts=DARK, wm2_age=64800.0),
                  when=DAWN)[0].connected


def test_a_poor_forecast_stops_preheat():
    decision, _ = heater(heat_world(volts=DARK, wm2=150.0), when=DAWN)
    assert not decision.connected
    assert "forecast" in decision.reason and "150" in decision.reason
    assert heater(heat_world(volts=DARK, wm2=150.5), when=DAWN)[0].connected


def test_an_untrusted_clock_stops_preheat():
    decision, _ = heater(heat_world(volts=DARK), when=DAWN, trusted=False,
                         suns=[])
    assert not decision.connected
    assert "clock" in decision.reason


def test_an_untrusted_clock_stops_preheat_even_with_sun_times_supplied():
    decision, _ = heater(heat_world(volts=DARK), when=DAWN, trusted=False)
    assert not decision.connected
    assert "clock" in decision.reason


def test_an_untrusted_clock_leaves_ordinary_heat_alone():
    assert heater(when=NOON, trusted=False, suns=[])[0].connected


def test_preheat_never_runs_on_stale_temperatures():
    spec = dict(HEATER, preheat=dict(PREHEAT, soc_stale_after=3600.0))
    decision, _ = heater(heat_world(volts=DARK, temp_age=601.0), when=DAWN,
                         spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.NO_READING


def test_preheat_never_runs_when_the_sensors_disagree():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 60.0), volts=DARK),
                         when=DAWN)
    assert not decision.connected


def test_a_heater_with_no_preheat_block_stays_off_in_the_dark():
    decision, _ = heater(heat_world(volts=DARK), when=DAWN,
                         spec=dict(HEATER, preheat=None))
    assert not decision.connected


def test_preheat_is_held_by_the_dwell_like_any_other_start():
    spec = dict(HEATER, heat_dwell=300.0)
    decision, state = heater(heat_world(volts=DARK), when=DAWN, spec=spec)
    assert not decision.connected
    decision, _ = heater(heat_world(volts=DARK), state=state, mono=300.0,
                         when=DAWN, spec=spec)
    assert decision.connected


# ... with no temperature to go on

def test_with_no_temperature_it_heats_on_production_alone():
    decision, _ = heater(heat_world(temps=UNREADABLE))
    assert decision.connected
    assert decision.reason_code == decide.NO_READING
    assert decision.decided_on == 100.0
    assert "production" in decision.reason


def test_with_stale_temperatures_it_heats_on_production_alone():
    assert heater(heat_world(temp_age=601.0))[0].connected


def test_the_fallback_needs_panel_volts_above_the_threshold():
    assert not heater(heat_world(temps=UNREADABLE, volts=80.0))[0].connected
    assert heater(heat_world(temps=UNREADABLE, volts=80.1))[0].connected


def test_the_fallback_does_not_heat_in_the_dark():
    decision, _ = heater(heat_world(temps=UNREADABLE, volts=DARK))
    assert not decision.connected
    assert decision.reason_code == decide.NO_READING


def test_with_neither_temperature_nor_production_it_heats_by_default():
    decision, state = heater(heat_world(temps=UNREADABLE, volts=None))
    assert decision.connected
    assert decision.reason_code == decide.NO_READING
    assert decision.decided_on is None


def test_a_running_heater_keeps_running_when_nothing_at_all_can_be_read():
    state = heating()
    decision, _ = heater(heat_world(temps=UNREADABLE, volts=None), state=state,
                         mono=30.0)
    assert decision.connected


def test_sensors_that_disagree_with_no_production_reading_stay_off():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 60.0), volts=None))
    assert not decision.connected
    assert decision.reason_code == decide.NO_READING


def test_a_fresh_sensor_at_the_hard_stop_beats_the_default_heat():
    decision, _ = heater(heat_world(temps=(104.0, None, None, None),
                                    volts=None))
    assert not decision.connected


# ... the charge floor

FLOORED = dict(HEATER, charge_floor={
    "sources": PREHEAT["soc_sources"], "below_pct": 50.0, "stale_after": 600.0})


def test_above_the_charge_floor_nothing_changes():
    assert heater(heat_world(soc=(60.0, 60.0)), spec=FLOORED)[0].connected
    assert heater(heat_world(temps=UNREADABLE, soc=(60.0, 50.0)),
                  spec=FLOORED)[0].connected


def test_below_the_charge_floor_confirmed_cold_and_charging_still_heats():
    decision, _ = heater(heat_world(soc=(45.0, 60.0)), spec=FLOORED)
    assert decision.connected


def test_below_the_charge_floor_one_low_pack_holds_the_heat_back_on_a_fallback():
    decision, _ = heater(heat_world(temps=UNREADABLE, soc=(45.0, 60.0)),
                         spec=FLOORED)
    assert not decision.connected
    assert "below 50" in decision.reason


def test_below_the_charge_floor_no_temperature_and_no_production_stays_off():
    decision, _ = heater(heat_world(temps=UNREADABLE, volts=None,
                                    soc=(45.0, 45.0)), spec=FLOORED)
    assert not decision.connected


def test_below_the_charge_floor_missing_production_stays_off():
    decision, _ = heater(heat_world(volts=None, soc=(45.0, 45.0)),
                         spec=FLOORED)
    assert not decision.connected


def test_below_the_charge_floor_disagreeing_sensors_stay_off():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 50.1),
                                    soc=(45.0, 45.0)), spec=FLOORED)
    assert not decision.connected


def test_below_the_charge_floor_preheat_stays_off():
    decision, _ = heater(heat_world(volts=DARK, soc=(45.0, 45.0)), when=DAWN,
                         spec=FLOORED)
    assert not decision.connected


def test_an_unreadable_charge_does_not_hold_the_heat_back():
    world = heat_world(temps=UNREADABLE, soc=(None, None))
    assert heater(world, spec=FLOORED)[0].connected


def test_a_stale_charge_does_not_hold_the_heat_back():
    world = heat_world(temps=UNREADABLE, soc=(45.0, 45.0), temp_age=601.0)
    assert heater(world, spec=FLOORED)[0].connected


def test_sensors_that_disagree_fall_back_to_production():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 50.1)))
    assert decision.connected
    assert decision.reason_code == decide.NO_READING
    assert "disagree" in decision.reason


def test_sensors_exactly_at_the_limit_do_not_count_as_disagreeing():
    decision, _ = heater(heat_world(temps=(35.0, 35.0, 35.0, 50.0)))
    assert decision.reason_code == decide.THERMAL


def test_sensors_that_disagree_in_the_dark_stay_off():
    assert not heater(heat_world(temps=(35.0, 35.0, 35.0, 60.0),
                                 volts=DARK))[0].connected


def test_refusing_on_stale_data_leaves_it_off_with_the_sun_up():
    spec = dict(HEATER, on_stale_data="deny")
    decision, _ = heater(heat_world(temps=UNREADABLE), spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.NO_READING
    assert not heater(heat_world(temps=(35.0, 35.0, 35.0, 60.0)),
                      spec=spec)[0].connected


def test_the_fallback_waits_out_the_dwell():
    spec = dict(HEATER, heat_dwell=300.0)
    world = heat_world(temps=UNREADABLE)
    decision, state = heater(world, spec=spec)
    assert not decision.connected
    decision, _ = heater(world, state=state, mono=300.0, spec=spec)
    assert decision.connected


def test_a_pin_is_not_timed_until_a_reading_has_informed_a_decision():
    """Nothing reaches the pin before that, so a timer started on it would hold
    the first real decision against a drive that never went out."""
    spec = dict(HEATER, min_off=900.0)
    _, state = heater(heat_world(temps=UNREADABLE, volts=None), spec=spec)
    assert "commanded" not in state
    decision, _ = heater(state=state, mono=10.0, spec=spec)
    assert decision.connected


# ... the limits

def run_for(seconds, state, start, world=None, when=NOON, trusted=True,
            spec=None, step=60.0):
    """Walk the loop forward, returning the last decision, state and time."""
    decision = None
    mono = start
    while mono < start + seconds:
        mono += step
        decision, state = heater(world, state=state, mono=mono, when=when,
                                 trusted=trusted, spec=spec,
                                 suns=None if trusted else [])
    return decision, state, mono


def capped(**changes):
    return dict(HEATER, max_run_per_day=3600.0, **changes)


def test_the_daily_cap_stops_a_running_heater_and_says_so():
    spec = capped()
    state = heating(spec=spec)
    decision, state, _ = run_for(3540.0, state, 0.0, spec=spec)
    assert decision.connected
    decision, state, _ = run_for(60.0, state, 3540.0, spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER
    assert "max_run_per_day" in decision.reason


def test_the_daily_cap_is_not_held_up_by_the_stop_dwell():
    spec = capped(stop_dwell=3600.0)
    state = heating(spec=spec)
    decision, _, _ = run_for(3600.0, state, 0.0, spec=spec)
    assert not decision.connected


def test_the_daily_cap_holds_until_the_next_local_day():
    spec = capped()
    state = heating(spec=spec)
    _, state, mono = run_for(3600.0, state, 0.0, spec=spec)
    late = NOON.replace(hour=23, minute=59)
    decision, state = heater(state=state, mono=mono + 60.0, when=late, spec=spec)
    assert not decision.connected
    assert "max_run_per_day" in decision.reason
    tomorrow = NOON.replace(day=22, hour=0, minute=1)
    decision, _ = heater(state=state, mono=mono + 120.0, when=tomorrow, spec=spec)
    assert decision.connected


def test_running_time_before_midnight_does_not_count_against_the_day_after():
    spec = capped()
    night = NOON.replace(hour=23, minute=40)
    state = heating(spec=spec, when=night)
    _, state, mono = run_for(1800.0, state, 0.0, spec=spec, when=night)
    after = NOON.replace(day=22, hour=0, minute=10)
    decision, state, mono = run_for(1800.0, state, mono, when=after, spec=spec)
    assert decision.connected


def test_preheat_time_counts_against_the_daily_cap():
    spec = capped()
    dark = heat_world(volts=DARK)
    state = heating(world=dark, when=DAWN, spec=spec)
    _, state, mono = run_for(3600.0, state, 0.0, world=dark, when=DAWN, spec=spec)
    decision, _ = heater(state=state, mono=mono + 60.0, when=NOON, spec=spec)
    assert not decision.connected
    assert "max_run_per_day" in decision.reason


def test_the_daily_cap_applies_to_the_fallback():
    spec = capped()
    world = heat_world(temps=UNREADABLE)
    state = heating(world=world, spec=spec)
    decision, _, _ = run_for(3600.0, state, 0.0, world=world, spec=spec)
    assert not decision.connected
    assert "max_run_per_day" in decision.reason


def test_the_daily_cap_counts_time_a_force_on_kept_it_running():
    spec = capped()
    switches = forced("on")
    state = heating(spec=spec, world=heat_world(temps=(60.0,) * 4),
                    switches=switches)
    mono = 0.0
    while mono < 3600.0:
        mono += 60.0
        _, state = heater(heat_world(temps=(60.0,) * 4), state=state, mono=mono,
                          spec=spec, switches=switches)
    decision, _ = heater(state=state, mono=mono + 60.0, spec=spec)
    assert not decision.connected
    assert "max_run_per_day" in decision.reason


def test_a_force_on_gets_past_the_daily_cap():
    spec = capped()
    state = heating(spec=spec)
    _, state, mono = run_for(3600.0, state, 0.0, spec=spec)
    decision, _ = heater(state=state, mono=mono + 60.0, spec=spec,
                         switches=forced("on"))
    assert decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_the_running_time_uses_the_monotonic_clock_and_not_the_wall():
    """The wall clock can step by hours when it first synchronises. Every pass
    here reads the same wall time and only the monotonic clock moves."""
    spec = capped()
    state = heating(spec=spec)
    decision, _, _ = run_for(3600.0, state, 0.0, spec=spec, when=NOON)
    assert not decision.connected


def test_an_untrusted_clock_caps_on_a_rolling_day():
    spec = capped()
    state = heating(spec=spec, trusted=False, suns=[])
    decision, state, mono = run_for(3600.0, state, 0.0, spec=spec, trusted=False)
    assert not decision.connected
    assert "24 hours" in decision.reason
    decision, state = heater(state=state, mono=mono + 3600.0, trusted=False,
                             suns=[], spec=spec)
    assert not decision.connected, "still inside the rolling day"
    decision, _ = heater(state=state, mono=mono + 86400.0, trusted=False,
                         suns=[], spec=spec)
    assert decision.connected


def test_a_rolling_day_lets_older_running_time_fall_away_gradually():
    spec = capped()
    state = heating(spec=spec, trusted=False, suns=[])
    _, state, mono = run_for(3600.0, state, 0.0, spec=spec, trusted=False)
    assert mono == 3600.0
    # At 24 hours and one minute the first minute of the run has fallen away.
    decision, _ = heater(state=state, mono=86400.0 + 60.0, trusted=False,
                         suns=[], spec=spec)
    assert decision.connected


def test_a_clock_that_becomes_trusted_keeps_the_running_time_of_this_local_day():
    spec = capped()
    state = heating(spec=spec, trusted=False, suns=[])
    _, state, mono = run_for(3600.0, state, 0.0, spec=spec, trusted=False)
    decision, _ = heater(state=state, mono=mono + 60.0, spec=spec, when=NOON)
    assert not decision.connected
    assert "max_run_per_day" in decision.reason


def test_running_records_older_than_any_window_are_dropped():
    spec = capped()
    state = heating(spec=spec)
    _, state, mono = run_for(600.0, state, 0.0, spec=spec)
    _, state = heater(heat_world(temps=(60.0,) * 4), state=state, mono=mono + 60.0,
                      spec=spec)
    _, state = heater(heat_world(temps=(60.0,) * 4), state=state,
                      mono=mono + 3 * 86400.0, spec=spec)
    assert state["runs"] == []


def test_the_cooldown_is_the_off_time_between_runs():
    spec = dict(HEATER, cooldown=900.0)
    state = heating(spec=spec)
    _, state = heater(heat_world(temps=(60.0,) * 4), state=state, mono=60.0,
                      spec=spec)
    decision, state = heater(state=state, mono=120.0, spec=spec)
    assert not decision.connected
    assert decision.reason_code == decide.HELD_BY_TIMER
    assert "cooldown" in decision.reason
    decision, state = heater(state=state, mono=959.0, spec=spec)
    assert not decision.connected
    decision, _ = heater(state=state, mono=960.0, spec=spec)
    assert decision.connected


def test_the_cooldown_follows_the_cap_into_the_next_day():
    spec = capped(cooldown=900.0)
    night = NOON.replace(hour=23, minute=0)
    state = heating(spec=spec, when=night)
    _, state, mono = run_for(3600.0, state, 0.0, spec=spec, when=night)
    tomorrow = NOON.replace(day=22, hour=0, minute=5)
    decision, state = heater(state=state, mono=mono + 300.0, when=tomorrow,
                             spec=spec)
    assert not decision.connected
    assert "cooldown" in decision.reason
    decision, _ = heater(state=state, mono=mono + 900.0, when=tomorrow, spec=spec)
    assert decision.connected


def test_the_cooldown_does_not_interrupt_a_run():
    spec = dict(HEATER, cooldown=900.0)
    state = heating(spec=spec)
    decision, _, _ = run_for(1800.0, state, 0.0, spec=spec)
    assert decision.connected


def test_a_force_on_gets_past_the_cooldown():
    spec = dict(HEATER, cooldown=900.0)
    state = heating(spec=spec)
    _, state = heater(heat_world(temps=(60.0,) * 4), state=state, mono=60.0,
                      spec=spec)
    decision, _ = heater(state=state, mono=120.0, spec=spec,
                         switches=forced("on"))
    assert decision.connected


# ... the operator

def test_a_force_on_runs_it_when_the_rules_would_not():
    decision, _ = heater(heat_world(temps=(60.0,) * 4), switches=forced("on"))
    assert decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_a_force_off_stops_it_when_the_rules_would_heat():
    decision, _ = heater(switches=forced("off"))
    assert not decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_a_force_on_is_ignored_while_the_clock_is_untrusted():
    decision, _ = heater(heat_world(temps=(60.0,) * 4), switches=forced("on"),
                         trusted=False, suns=[])
    assert not decision.connected


def test_the_shedding_switch_does_not_touch_this_load():
    off = {"shedding_enabled": False, "loads": {}}
    assert not heater(heat_world(temps=(60.0,) * 4), switches=off)[0].connected
    assert heater(switches=off)[0].connected


# -- an operator holds a load at a level ------------------------------------

def held(level, expires=None, loads=None, **extra):
    entry = {"force": "level", "level": level,
             "expires_epoch": LATER if expires is None else expires}
    entry.update(extra)
    return {"shedding_enabled": True, "loads": loads or {"cameras": entry}}


def test_a_level_held_in_the_day_leaves_the_load_running_as_that_level_does():
    decision, _ = run(80.0, now=at(12), switches=held(1))
    assert decision.connected
    assert decision.reason_code == decide.OVERRIDE
    assert decision.reason == (
        "forced to Day only (on 05:00 to 22:00, off at night) by an operator")


def test_a_level_held_at_night_turns_the_load_off_whatever_the_battery_reads():
    decision, _ = run(80.0, now=at(23), switches=held(1))
    assert not decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_the_deepest_level_turns_the_load_off():
    decision, _ = run(80.0, now=at(12), switches=held(3))
    assert not decision.connected
    assert decision.reason == "forced to Off to save battery by an operator"


def test_a_held_level_keeps_the_level_the_battery_chose_as_the_published_one():
    _, state = run(45.0, now=at(12))
    decision, state = run(45.0, now=at(12), state=state, switches=held(3))
    assert decision.tier == 1
    assert state["cameras"]["latched"] == {"0": True, "1": False,
                                           "2": False}


def test_a_held_level_beats_the_shedding_switch():
    switches = held(1)
    switches["shedding_enabled"] = False
    decision, _ = run(80.0, now=at(23), switches=switches)
    assert not decision.connected
    assert decision.reason_code == decide.OVERRIDE


def test_the_floor_wins_over_a_held_level():
    decision, _ = run(80.0, cell=3.0, now=at(12), switches=held(1))
    assert not decision.connected
    assert decision.reason_code == decide.FLOOR


def test_a_hold_past_its_expiry_holds_nothing():
    decision, _ = run(80.0, now=at(12), switches=held(3, expires=EARLIER))
    assert decision.connected
    assert decision.reason_code != decide.OVERRIDE


@pytest.mark.parametrize("level", [0, 4, -1, 1.5, True, "1", None])
def test_a_hold_at_a_level_the_ladder_does_not_have_holds_nothing(level):
    decision, _ = run(80.0, now=at(12), switches=held(level))
    assert decision.connected
    assert decision.reason_code != decide.OVERRIDE


def test_a_hold_with_no_readable_expiry_holds_nothing():
    decision, _ = run(80.0, now=at(12),
                      switches=held(3, expires="soon"))
    assert decision.connected


def test_an_untrusted_clock_holds_only_a_level_that_never_runs():
    off, _ = run(80.0, now=at(12), switches=held(3), clock_trusted=False)
    assert not off.connected
    assert off.reason_code == decide.OVERRIDE
    on, _ = run(80.0, now=at(23), switches=held(1), clock_trusted=False)
    assert on.connected
    assert on.reason_code != decide.OVERRIDE


def test_a_held_level_gets_past_the_minimum_run_time():
    first, state = run(80.0, now=at(12), spec=TIMED, mono=0.0)
    assert first.connected
    decision, _ = run(80.0, now=at(12), spec=TIMED, mono=10.0, state=state,
                      switches=held(3))
    assert not decision.connected


def test_a_hold_on_another_load_does_not_touch_this_one():
    decision, _ = run(80.0, now=at(12),
                      switches=held(3, loads={"other": {
                          "force": "level", "level": 3,
                          "expires_epoch": LATER}}))
    assert decision.connected


def test_a_held_level_runs_only_while_every_step_of_it_permits():
    ladder = dict(LADDER, tiers=[
        {"below_pct": 50.0, "schedule": {"type": "clock",
                                         "on_from": 6 * 60, "on_to": 20 * 60}},
        {"below_pct": 25.0, "schedule": {"type": "clock",
                                         "on_from": 5 * 60, "on_to": 22 * 60}},
        {"below_pct": 10.0, "schedule": {"type": "never"}},
    ])
    nested = dict(SPEC, shed_ladder=ladder)
    late, _ = run(80.0, now=at(21), switches=held(2), spec=nested)
    assert not late.connected
    inside, _ = run(80.0, now=at(19), switches=held(2), spec=nested)
    assert inside.connected


def test_a_level_that_never_runs_stays_held_past_its_expiry_on_an_untrusted_clock():
    decision, _ = run(80.0, now=at(12), switches=held(3, expires=EARLIER),
                      clock_trusted=False)
    assert not decision.connected
    assert decision.reason_code == decide.OVERRIDE


@pytest.mark.parametrize("expires", [float("inf"), float("nan")])
def test_a_hold_or_force_with_an_expiry_that_is_not_finite_holds_nothing(
        expires):
    level, _ = run(80.0, now=at(12), switches=held(3, expires=expires))
    assert level.connected
    forced_off = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "off", "expires_epoch": expires}}}
    off, _ = run(80.0, now=at(12), switches=forced_off)
    assert off.connected


# -- a level held as a minimum or a cap --------------------------------------

def bounded(level, bound, **extra):
    return held(level, bound=bound, **extra)


def deep(soc):
    """A state with the battery's own levels latched for this charge."""
    return settle(soc)[1]


def test_a_minimum_gives_the_load_its_level_when_the_battery_has_shed_deeper():
    state = deep(20.0)
    decision, _ = run(20.0, now=at(12), state=state,
                      switches=bounded(1, "at_least"))
    assert decision.connected and decision.reason_code == decide.OVERRIDE
    assert decision.tier == 2


def test_a_minimum_changes_nothing_while_the_battery_gives_as_much():
    state = deep(45.0)
    decision, _ = run(45.0, now=at(12), state=state,
                      switches=bounded(2, "at_least"))
    assert decision.reason_code != decide.OVERRIDE


def test_a_cap_sheds_a_load_the_battery_would_run():
    decision, _ = run(80.0, now=at(23), switches=bounded(1, "at_most"))
    assert not decision.connected and decision.reason_code == decide.OVERRIDE


def test_a_cap_changes_nothing_while_the_battery_has_shed_as_deep():
    state = deep(20.0)
    decision, _ = run(20.0, now=at(12), state=state,
                      switches=bounded(1, "at_most"))
    assert decision.reason_code != decide.OVERRIDE


def test_a_minimum_is_not_held_while_the_clock_is_untrusted():
    state = deep(20.0)
    decision, _ = run(20.0, now=at(12), state=state, clock_trusted=False,
                      switches=bounded(1, "at_least"))
    assert decision.reason_code != decide.OVERRIDE


def test_a_cap_that_includes_a_step_that_never_runs_is_held_without_a_clock():
    decision, _ = run(80.0, clock_trusted=False,
                      switches=bounded(3, "at_most"))
    assert not decision.connected and decision.reason_code == decide.OVERRIDE
    decision, _ = run(80.0, clock_trusted=False,
                      switches=bounded(1, "at_most"))
    assert decision.reason_code != decide.OVERRIDE


def test_a_level_with_an_unknown_bound_holds_nothing():
    decision, _ = run(80.0, switches=bounded(3, "about"))
    assert decision.connected and decision.reason_code != decide.OVERRIDE


def test_the_floor_wins_over_a_minimum():
    decision, _ = run(80.0, cell=3.0, switches=bounded(1, "at_least"))
    assert not decision.connected and decision.reason_code == decide.FLOOR


# -- overrides that add load while the battery is low ------------------------

@pytest.mark.parametrize("entry", [
    {"force": "on"},
    {"force": "level", "level": 1, "bound": "at_least"},
    {"force": "level", "level": 1},
])
def test_a_blocked_battery_drops_an_override_that_adds_load(entry):
    state = deep(20.0)
    entry = dict(entry, expires_epoch=LATER)
    decision, new_state = run(20.0, now=at(12), state=state, blocked=True,
                              switches={"shedding_enabled": True,
                                        "loads": {"cameras": entry}})
    assert decision.reason_code != decide.OVERRIDE
    assert not decision.connected
    assert "not applied while the battery is low" in decision.reason
    assert new_state["cameras"]["override_ignored"] == ["cameras"]


@pytest.mark.parametrize("entry", [
    {"force": "off"},
    {"force": "level", "level": 3},
    {"force": "level", "level": 1, "bound": "at_most"},
])
def test_a_blocked_battery_keeps_an_override_that_sheds(entry):
    entry = dict(entry, expires_epoch=LATER)
    decision, new_state = run(80.0, now=at(12), blocked=True,
                              switches={"shedding_enabled": True,
                                        "loads": {"cameras": entry}})
    assert "override_ignored" not in new_state["cameras"]
    assert decision.reason_code == decide.OVERRIDE


def test_an_open_battery_drops_nothing():
    state = deep(20.0)
    decision, new_state = run(20.0, now=at(12), state=state,
                              switches=bounded(1, "at_least"))
    assert decision.connected
    assert "override_ignored" not in new_state["cameras"]


def test_a_dropped_override_is_not_remembered_on_the_next_pass():
    state = deep(20.0)
    _, state = run(20.0, now=at(12), state=state, blocked=True,
                   switches=bounded(1, "at_least"))
    _, state = run(20.0, now=at(12), state=state, blocked=True,
                   switches={"shedding_enabled": True, "loads": {}})
    assert "override_ignored" not in state["cameras"]


def test_a_cap_still_binds_while_shedding_is_off():
    state = deep(20.0)
    off = bounded(1, "at_most")
    off["shedding_enabled"] = False
    decision, _ = run(20.0, now=at(23), state=state, switches=off)
    assert not decision.connected and decision.reason_code == decide.OVERRIDE


def test_a_minimum_does_not_remove_service_while_shedding_is_off():
    state = deep(20.0)
    off = bounded(1, "at_least")
    off["shedding_enabled"] = False
    decision, _ = run(20.0, now=at(23), state=state, switches=off)
    assert decision.connected


def test_a_dropped_override_that_sheds_gets_past_the_minimum_run_time():
    state = settle(80.0, spec=TIMED)[1]
    _, state = run(20.0, now=at(12), state=state, spec=TIMED, mono=2.0)
    waiting, _ = run(20.0, now=at(12), state=state, spec=TIMED, mono=3.0)
    assert waiting.reason_code == decide.HELD_BY_TIMER and waiting.connected
    entry = {"force": "on", "expires_epoch": LATER}
    dropped, _ = run(20.0, now=at(12), state=state, spec=TIMED, mono=3.0,
                     blocked=True,
                     switches={"shedding_enabled": True,
                               "loads": {"cameras": entry}})
    assert not dropped.connected
    assert dropped.reason_code != decide.HELD_BY_TIMER


def test_a_dropped_override_does_not_release_a_load_the_floor_shed():
    entry = {"force": "on", "expires_epoch": LATER}
    forced = {"shedding_enabled": True, "loads": {"cameras": entry}}
    _, state = run(80.0, cell=3.30, now=at(23), spec=TIMED, mono=0.0)
    _, state = run(80.0, cell=3.10, now=at(23), spec=TIMED, state=state,
                   mono=1000.0)
    assert state["cameras"]["commanded_by_floor"] is True
    _, state = run(80.0, cell=3.30, now=at(23), spec=TIMED, state=state,
                   mono=1010.0, blocked=True, switches=forced)
    assert state["cameras"]["commanded_by_floor"] is True
    decision, _ = run(80.0, cell=3.30, now=at(23), spec=TIMED, state=state,
                      mono=1020.0)
    assert decision.reason_code == decide.HELD_BY_TIMER


def forced_on_at_night():
    """A camera load forced on at night, on a battery whose tier would shed
    it, and running."""
    forced = {"shedding_enabled": True,
              "loads": {"cameras": {"force": "on", "expires_epoch": LATER}}}
    decision, state = settle(20.0, spec=TIMED, now=at(23), switches=forced)
    assert decision.connected and decision.reason_code == decide.OVERRIDE
    return forced, state


def test_a_gap_in_the_charge_readings_keeps_a_forced_on_load_running():
    forced, state = forced_on_at_night()
    for step in range(1, 30):
        decision, state = run(None, cell=None, now=at(23), state=state,
                              spec=TIMED, switches=forced, mono=step * 60.0,
                              blocked=True, charge_known=False)
        assert decision.connected, decision.reason
        assert "override_ignored" not in state["cameras"]
    assert "no charge reading is fresh" in decision.reason
    decision, _ = run(40.0, now=at(23), state=state, spec=TIMED,
                      switches=forced, mono=1900.0)
    assert decision.connected
    assert state["cameras"]["since"] < 60.0, "the load cycled"


def test_a_gap_in_the_charge_readings_does_not_start_a_forced_load_that_is_off():
    forced = {"shedding_enabled": True,
              "loads": {"cameras": {"force": "on", "expires_epoch": LATER}}}
    _, state = settle(20.0, spec=TIMED, now=at(23))
    off, state = run(20.0, now=at(23), state=state, spec=TIMED, mono=1000.0)
    assert not off.connected
    decision, _ = run(None, cell=None, now=at(23), state=state, spec=TIMED,
                      switches=forced, mono=1010.0, blocked=True,
                      charge_known=False)
    assert not decision.connected


def test_a_gap_does_not_start_an_override_the_guard_was_already_dropping():
    forced = {"shedding_enabled": True,
              "loads": {"cameras": {"force": "on", "expires_epoch": LATER}}}
    _, state = settle(80.0, spec=TIMED, now=at(12))
    # Running by its own schedule, with the force on dropped by a low charge.
    dropped, state = run(12.0, now=at(12), state=state, spec=TIMED,
                         switches=forced, mono=1000.0, blocked=True)
    assert state["cameras"].get("override_ignored")
    decision, _ = run(None, cell=None, now=at(12), state=state, spec=TIMED,
                      switches=forced, mono=1060.0, blocked=True,
                      charge_known=False)
    assert decision.reason_code != decide.OVERRIDE, (
        "a gap in the readings applied an override that was never in effect")


def test_a_gap_in_the_charge_readings_does_not_cycle_a_load_with_shedding_off():
    off = {"shedding_enabled": False, "loads": {}}
    decision, state = settle(40.0, spec=TIMED, now=at(23), switches=off)
    assert decision.connected
    for step in range(1, 5):
        decision, state = run(None, cell=None, now=at(23), state=state,
                              spec=TIMED, switches=off, mono=step * 60.0,
                              blocked=True, charge_known=False)
        assert decision.connected, "the gap shed a load that shedding was off for"


def test_a_gap_does_not_undo_a_guard_that_was_reading_shedding_as_on():
    off = {"shedding_enabled": False, "loads": {}}
    _, state = settle(18.0, spec=TIMED, now=at(23), switches=off)
    # A fresh low reading: the guard reads the stored off as on, and sheds.
    shed, state = run(18.0, now=at(23), state=state, spec=TIMED,
                      switches=off, mono=1000.0, blocked=True)
    assert not shed.connected
    assert decide.SHEDDING_SWITCH in state["cameras"]["override_ignored"]
    for step in range(1, 6):
        decision, state = run(None, cell=None, now=at(23), state=state,
                              spec=TIMED, switches=off,
                              mono=1000.0 + step * 60.0, blocked=True,
                              charge_known=False)
        assert not decision.connected, "a gap started a load the guard shed"


def test_a_fresh_low_charge_still_drops_a_force_on_past_the_minimum_run():
    forced, state = forced_on_at_night()
    decision, state = run(12.0, now=at(23), state=state, spec=TIMED,
                          switches=forced, mono=60.0, blocked=True)
    assert not decision.connected
    assert decision.reason_code != decide.HELD_BY_TIMER
    assert state["cameras"]["override_ignored"] == ["cameras"]


# -- the guard on other loads, and the longest override ----------------------

def test_a_dropped_force_on_leaves_a_vent_fan_to_its_own_band_as_an_expiry_does():
    entry = {"force": "on", "expires_epoch": LATER}
    forced = {"shedding_enabled": True, "loads": {"vent_fan": entry}}

    def step(inside, mono, blocked):
        return decide.decide(
            at(12), mono, True,
            {"box": {"fields": {"temp": inside}, "age_seconds": 1.0},
             "outdoor_temp": {"fields": {"temp": 70.0}, "age_seconds": 1.0}},
            forced, {"vent_fan": VENT}, step.state, SUNS, blocked=blocked)

    step.state = {}
    decisions, step.state = step(78.0, 0.0, False)
    assert decisions["vent_fan"].connected
    decisions, step.state = step(78.0, 100000.0, True)
    assert decisions["vent_fan"].connected
    assert step.state["vent_fan"]["override_ignored"] == ["vent_fan"]
    decisions, step.state = step(70.0, 100400.0, True)
    decisions, step.state = step(70.0, 100800.0, True)
    assert not decisions["vent_fan"].connected


def test_the_shedding_switch_reads_as_on_while_blocked():
    state = deep(20.0)
    off = {"shedding_enabled": False, "loads": {}}
    decision, new_state = run(20.0, now=at(12), state=state, switches=off,
                              blocked=True)
    assert not decision.connected
    assert decision.reason_code != decide.SHEDDING_DISABLED
    assert new_state["cameras"]["override_ignored"] == ["_shedding"]


def test_a_camera_the_shedding_switch_kept_running_is_shed_past_the_run_time():
    off = {"shedding_enabled": False, "loads": {}}
    state = settle(80.0, spec=TIMED)[1]
    _, state = run(20.0, now=at(12), state=state, spec=TIMED, mono=2.0,
                   switches=off)
    decision, _ = run(20.0, now=at(12), state=state, spec=TIMED, mono=3.0,
                      switches=off, blocked=True)
    assert not decision.connected
    assert decision.reason_code != decide.HELD_BY_TIMER


def test_an_override_further_off_than_the_longest_is_not_read():
    far = {"shedding_enabled": True, "loads": {"cameras": {
        "force": "off", "expires_epoch": LATER + 86400 * 3}}}
    decisions, _ = decide.decide(
        at(12), 0.0, True, reading(80.0, 3.30), far, {"cameras": SPEC}, {},
        SUNS, longest=43200.0)
    assert decisions["cameras"].reason_code != decide.OVERRIDE
    decisions, _ = decide.decide(
        at(12), 0.0, True, reading(80.0, 3.30), far, {"cameras": SPEC}, {},
        SUNS)
    assert decisions["cameras"].reason_code == decide.OVERRIDE


GUARDED_FAN = {"type": "cpu_fan", "min_run": 120.0, "min_off": 120.0,
       "source": {"device": "host", "field": "cpu_f"}, "stale_after": 600.0,
       "run_above_f": 160.0, "stop_below_f": 140.0}


def guarded_fan(hot, state, mono, switches=None, blocked=False):
    decisions, new_state = decide.decide(
        at(12), mono, True,
        {"host": {"fields": {"cpu_f": hot}, "age_seconds": 1.0}},
        switches or {"shedding_enabled": True, "loads": {}},
        {"fan": GUARDED_FAN}, state, SUNS, blocked=blocked)
    return decisions["fan"], new_state


def test_a_fan_the_automation_wants_on_keeps_running_while_a_force_is_ignored():
    forced = {"shedding_enabled": True, "loads": {"fan": {
        "force": "on", "expires_epoch": LATER}}}
    decision, state = guarded_fan(170.0, {}, 0.0)
    assert decision.connected
    ran = 0
    for step in range(1, 40):
        decision, state = guarded_fan(170.0, state, step * 10.0, switches=forced,
                              blocked=True)
        ran += decision.connected
    assert ran >= 38


def test_an_override_ends_up_to_the_longest_is_read_and_beyond_it_is_not():
    for ahead, read in ((43200.0 + 30, True), (43200.0 + 120, False)):
        entry = {"force": "off", "expires_epoch": at(12).timestamp() + ahead}
        decisions, _ = decide.decide(
            at(12), 0.0, True, reading(80.0, 3.30),
            {"shedding_enabled": True, "loads": {"cameras": entry}},
            {"cameras": SPEC}, {}, SUNS, longest=43200.0)
        assert (decisions["cameras"].reason_code == decide.OVERRIDE) is read


def test_a_force_that_was_never_in_force_does_not_stop_a_vent_fan_the_automation_runs():
    state = vent_running()
    forced = {"shedding_enabled": True, "loads": {"vent_fan": {
        "force": "on", "expires_epoch": LATER}}}
    for step in range(1, 6):
        decisions, state = decide.decide(
            at(12), 200.0 + step * 10, True,
            {"box": {"fields": {"temp": 78.0}, "age_seconds": 1.0},
             "outdoor_temp": {"fields": {"temp": 70.0}, "age_seconds": 1.0}},
            forced, {"vent_fan": VENT}, state, SUNS, blocked=True)
        assert decisions["vent_fan"].connected


def test_a_shedding_switch_left_off_does_not_hide_the_first_drop_of_an_override():
    off = {"shedding_enabled": False, "loads": {"cameras": {
        "force": "level", "level": 1, "expires_epoch": LATER}}}
    state = {}
    for mono, soc in ((0.0, 40.0), (10.0, 40.0), (20.0, 40.0)):
        _, state = run(soc, now=at(12), state=state, spec=TIMED, mono=mono,
                       switches=off, blocked=True)
    _, state = run(20.0, now=at(12), state=state, spec=TIMED, mono=30.0,
                   switches=off, blocked=True)
    decision, _ = run(20.0, now=at(12), state=state, spec=TIMED, mono=40.0,
                      switches=off, blocked=True)
    assert decision.reason_code != decide.HELD_BY_TIMER


# -- a load that goes off with the loads it follows --------------------------

#: The recorder keeps its own ladder, with no step that is in play above its
#: floor, so what it does here is what the loads it follows tell it.
FOLLOWER_LADDER = dict(LADDER, tiers=[
    {"below_pct": 5.0, "schedule": {"type": "never"}}])
FOLLOWER = {"type": "dc_branch", "shed_ladder": FOLLOWER_LADDER,
            "min_run": 0.0, "min_off": 0.0,
            "auto_off": {"follows": ["cameras_near", "cameras_far"],
                         "min_gap": 7200.0, "lead": 120.0}}


def camera(on_from, on_to):
    ladder = dict(LADDER, tiers=[{"below_pct": 50.0, "schedule": {
        "type": "clock", "on_from": on_from, "on_to": on_to}}])
    return dict(SPEC, shed_ladder=ladder)


def follow(now, cameras, switches=None, state=None, soc=40.0, blocked=False,
           recorder=FOLLOWER):
    """The recorder's decision beside two camera loads, settled on soc."""
    specs = {"cameras_near": cameras[0], "cameras_far": cameras[1],
             "recorder": recorder}
    held = {"shedding_enabled": True, "loads": {}, "auto_off": {"recorder": True}}
    held.update(switches or {})
    state = state or {}
    for _ in range(2):
        decisions, state = decide.decide(
            now, 0.0, True, reading(soc, 3.30), held, specs, state, SUNS,
            blocked=blocked)
    return decisions["recorder"]


DAY_ONLY = (camera(5 * 60, 22 * 60), camera(5 * 60 + 5, 22 * 60))


def test_the_recorder_goes_off_two_minutes_after_the_last_camera_and_back_two_before_the_first():
    assert follow(at(22, 1), DAY_ONLY).connected is True
    assert follow(at(22, 2), DAY_ONLY).connected is False
    assert follow(at(22, 2), DAY_ONLY).reason_code == decide.AUTO_OFF
    assert follow(at(3), DAY_ONLY).connected is False
    assert follow(at(4, 57), DAY_ONLY).connected is False
    assert follow(at(4, 58), DAY_ONLY).connected is True


def test_the_reason_names_when_the_recorder_comes_back():
    assert "04:58" in follow(at(23), DAY_ONLY).reason


def test_the_recorder_stays_on_while_a_camera_runs():
    assert follow(at(12), DAY_ONLY).connected is True


def test_the_recorder_stays_on_when_the_cameras_are_off_for_no_more_than_the_gap():
    short = (camera(22 * 60 + 30, 21 * 60), camera(22 * 60 + 35, 21 * 60))
    assert follow(at(21, 30), short).connected is True
    exact = (camera(23 * 60, 21 * 60), camera(23 * 60, 21 * 60))
    assert follow(at(22), exact).connected is True


def test_the_recorder_does_nothing_unless_the_box_is_ticked():
    off = {"auto_off": {}}
    assert follow(at(23), DAY_ONLY, off).connected is True


def test_an_operator_force_on_keeps_the_recorder_up_through_the_stretch():
    forced = {"loads": {"recorder": {"force": "on",
                                     "expires_epoch": at(23).timestamp() + 3600}}}
    assert follow(at(23), DAY_ONLY, forced).connected is True


def test_a_camera_held_off_by_an_operator_lengthens_the_stretch():
    held = {"loads": {"cameras_near": {"force": "off",
                                       "expires_epoch": at(8).timestamp()},
                      "cameras_far": {"force": "off",
                                      "expires_epoch": at(8).timestamp()}}}
    assert follow(at(6), DAY_ONLY, held).connected is False
    assert "07:58" in follow(at(6), DAY_ONLY, held).reason
    assert follow(at(7, 58), DAY_ONLY, held).connected is True


def test_cameras_that_never_come_back_keep_the_recorder_off():
    never = dict(SPEC, shed_ladder=dict(LADDER, tiers=[
        {"below_pct": 50.0, "schedule": {"type": "never"}}]))
    decision = follow(at(12), (never, never))
    assert decision.connected is False
    assert "come back" in decision.reason


def test_the_recorder_is_not_kept_off_when_the_battery_is_above_every_step():
    assert follow(at(23), DAY_ONLY, soc=90.0).connected is True


def test_an_untrusted_clock_leaves_the_recorder_up():
    specs = {"cameras_near": DAY_ONLY[0], "cameras_far": DAY_ONLY[1],
             "recorder": FOLLOWER}
    switches = {"shedding_enabled": True, "loads": {},
                "auto_off": {"recorder": True}}
    decisions, _ = decide.decide(at(23), 0.0, False, reading(40.0, 3.30),
                                 switches, specs, {}, [])
    assert decisions["recorder"].connected is True


def both_cameras(entry):
    return {"cameras_near": dict(entry), "cameras_far": dict(entry)}


def test_a_camera_force_on_the_guard_drops_does_not_keep_the_recorder_up():
    forced = {"loads": both_cameras({"force": "on",
                                     "expires_epoch": at(23).timestamp() + 3600})}
    assert follow(at(23), DAY_ONLY, forced).connected is True
    decision = follow(at(23), DAY_ONLY, forced, blocked=True)
    assert decision.connected is False
    assert decision.reason_code == decide.AUTO_OFF


def test_a_camera_pinned_with_shedding_off_runs_as_its_pin_says():
    """With shedding off the battery gives every hour, and a pin still holds
    the camera to its level, as the decision does."""
    pinned = {"shedding_enabled": False, "loads": {"cameras_near": {
        "force": "level", "level": 1, "bound": "exactly",
        "expires_epoch": at(23).timestamp() + 3600}}}
    state = {"latched": {}}
    assert decide._runs_at("cameras_near", DAY_ONLY[0], state, pinned, at(23),
                           SUNS) is False
    assert decide._runs_at("cameras_near", DAY_ONLY[0], state, pinned, at(12),
                           SUNS) is True
    unpinned = {"shedding_enabled": False, "loads": {}}
    assert decide._runs_at("cameras_near", DAY_ONLY[0], {"latched": {"0": True}},
                           unpinned, at(23), SUNS) is True


def test_auto_off_holds_the_recorder_off_while_shedding_is_off():
    held = dict(both_cameras({"force": "off",
                              "expires_epoch": at(8).timestamp()}))
    off = {"shedding_enabled": False, "loads": held}
    decision = follow(at(6), DAY_ONLY, off)
    assert decision.connected is False
    assert decision.reason_code == decide.AUTO_OFF


def test_auto_off_holds_the_recorder_off_on_a_tier_shed_while_shedding_is_off():
    """The tiers shed the recorder too, and shedding off would run it."""
    deep = dict(FOLLOWER, shed_ladder=dict(FOLLOWER_LADDER, tiers=[
        {"below_pct": 50.0, "schedule": {"type": "never"}}]))
    held = dict(both_cameras({"force": "off",
                              "expires_epoch": at(8).timestamp()}))
    off = {"shedding_enabled": False, "loads": held}
    decision = follow(at(6), DAY_ONLY, off, recorder=deep)
    assert decision.connected is False
    assert decision.reason_code == decide.AUTO_OFF


def test_a_recorder_force_on_gets_past_auto_off_while_shedding_is_off():
    held = dict(both_cameras({"force": "off",
                              "expires_epoch": at(8).timestamp()}))
    held["recorder"] = {"force": "on", "expires_epoch": at(8).timestamp()}
    off = {"shedding_enabled": False, "loads": held}
    assert follow(at(6), DAY_ONLY, off).connected is True


#: A recorder with one step that runs all day, so a level held at that step
#: runs it.
ALL_DAY_FOLLOWER = dict(FOLLOWER, shed_ladder=dict(FOLLOWER_LADDER, tiers=[
    {"below_pct": 5.0, "schedule": {"type": "clock", "on_from": 0,
                                    "on_to": 1439}}]))


@pytest.mark.parametrize("bound", ["exactly", "at_most"])
def test_a_pin_or_cap_on_the_recorder_does_not_bring_it_back_from_auto_off(
        bound):
    loads = both_cameras({"force": "off", "expires_epoch": at(8).timestamp()})
    loads["recorder"] = {"force": "level", "level": 1, "bound": bound,
                         "expires_epoch": at(8).timestamp()}
    for shedding in (True, False):
        held = {"shedding_enabled": shedding, "loads": loads}
        decision = follow(at(6), DAY_ONLY, held, recorder=ALL_DAY_FOLLOWER)
        assert decision.connected is False, (bound, shedding)
        assert decision.reason_code == decide.AUTO_OFF

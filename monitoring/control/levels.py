"""Plain words for a shed level, from the steps of a ladder.

A ladder has steps, each with its own schedule, and a load runs only while
every latched step allows it. A level is the number of steps latched: none,
the first, the first two, and so on. This module names a level by what the
load does while it is held, so a person picks "Day only" and never a number.

The decision, the page and the command line all use these words, so what a
person selects, what the load is told and what the page shows cannot differ.
Nothing here decides anything.
"""


def _clock(minutes):
    return "%02d:%02d" % divmod(int(minutes) % 1440, 60)


def _covers(schedule, minute):
    start, end = schedule["on_from"], schedule["on_to"]
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _edge(edge):
    event, delta = edge
    seconds = int(delta.total_seconds())
    if seconds == 0:
        return event
    hours, rest = divmod(abs(seconds), 3600)
    amount = "%d min" % (abs(seconds) // 60) if rest else "%d h" % hours
    return "%s %s %s" % (amount, "before" if seconds < 0 else "after", event)


def _window_kind(window):
    return {("sunrise", "sunrise"): "dawn", ("sunset", "sunset"): "dusk",
            ("sunrise", "sunset"): "daylight",
            ("sunset", "sunrise"): "overnight"}[
        (window["from"][0], window["to"][0])]


def _solar_name(schedule):
    kinds = {_window_kind(window) for window in schedule["on_windows"]}
    return {frozenset(("dawn", "dusk")): "dawn and dusk only",
            frozenset(("dawn",)): "mornings only",
            frozenset(("dusk",)): "evenings only",
            frozenset(("daylight",)): "daylight only",
            frozenset(("overnight",)): "overnight only"}.get(
        frozenset(kinds), "set solar hours only")


def _clock_name(schedule):
    noon, midnight = _covers(schedule, 720), _covers(schedule, 0)
    if noon and not midnight:
        return "day only"
    if midnight and not noon:
        return "night only"
    return None


def _hours(schedule):
    if schedule["type"] == "clock":
        return "on %s to %s" % (_clock(schedule["on_from"]),
                                _clock(schedule["on_to"]))
    return "on " + ", and ".join(
        "from %s to %s" % (_edge(w["from"]), _edge(w["to"]))
        for w in schedule["on_windows"])


def schedule_mode(schedule):
    """The mode line for one battery step's schedule."""
    kind = schedule["type"]
    if kind == "never":
        return "Off to save battery"
    if kind == "clock":
        name = _clock_name(schedule)
        if name == "day only":
            return "Day only (%s, off at night)" % _hours(schedule)
        if name == "night only":
            return "Night only (%s, off by day)" % _hours(schedule)
        return "Set hours only (%s)" % _hours(schedule)
    return "%s (%s)" % (_solar_name(schedule).capitalize(), _hours(schedule))


def short(schedule):
    kind = schedule["type"]
    if kind == "never":
        return "off"
    if kind == "clock":
        return _clock_name(schedule) or _hours(schedule)
    return _solar_name(schedule).replace(" only", "")


def describe(latched):
    """The words for a level: what the load does while these steps are
    latched.

    The load runs only while every latched step allows it, so the deepest
    step is named and each shallower step whose hours can cut it further is
    named after it.
    """
    if not latched:
        return "Always on"
    if any(tier["schedule"]["type"] == "never" for tier in latched):
        return "Off to save battery"
    deepest = latched[-1]["schedule"]
    mode = schedule_mode(deepest)
    seen = [deepest]
    for tier in reversed(latched[:-1]):
        schedule = tier["schedule"]
        if schedule in seen:
            continue
        seen.append(schedule)
        mode += ", and only while %s" % _hours(schedule).replace("on ", "", 1)
    return mode


def choices(ladder):
    """The levels a person can hold a load at, as (level, words).

    Level 0, nothing latched, is left out: it is the same as forcing the
    load on. Two levels with the same words are one choice, the shallower,
    since holding either does the same thing.
    """
    out = []
    seen = set()
    for level in range(1, len(ladder["tiers"]) + 1):
        words = describe(ladder["tiers"][:level])
        if words in seen:
            continue
        seen.add(words)
        out.append((level, words))
    return out


def find(words, offered):
    """The (level, words) of `offered` that a person's words name, or None.

    Read as the words the page shows, ignoring case and runs of spaces. The
    start of the words is enough when it names one level only, so "dawn and
    dusk" names "Dawn and dusk only (...)".
    """
    wanted = " ".join(str(words).split()).lower()
    for level, text in offered:
        if text.lower() == wanted:
            return level, text
    starts = [(level, text) for level, text in offered
              if wanted and text.lower().startswith(wanted)]
    return starts[0] if len(starts) == 1 else None


def valid(level, tiers):
    """Whether a stored level is one these steps have: a whole number from
    one to the count of steps. A boolean or a fraction is not."""
    return (isinstance(level, int) and not isinstance(level, bool)
            and 1 <= level <= len(tiers))


def held_words(level, tiers):
    """The words for a stored level, or None when it is not one of the
    steps' levels."""
    return describe(tiers[:level]) if valid(level, tiers) else None

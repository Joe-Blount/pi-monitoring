"""What a whole day would cost in amp-hours at each shed level.

The load meter keeps what each branch draws by day and by night, and what
the site draws with every switched load off. A branch's ladder says when it
may run at each level. Together they say what a day as long as today's would
use if the cameras stood at that level all day, and nothing else changed.

Each scenario puts every branch with a ladder at the same depth. "Normal"
is depth zero: nothing shed. Depth k runs a branch only while each of its
first k steps permits it, as the controller does, and a branch with fewer
steps stays at its deepest. The scenario's text is the plain description of
that depth on the first branch with that many steps.

Only the base load and the branches with a ladder are in it. A branch wired
around its relay is in the base load already. A branch the node file turns
off, and that its wiring leaves running, runs all day at every level. The
ladders are lined up by position, not by battery threshold, so step two of
one branch stands beside step two of another. Irrigation, fans and heaters
are left out: they run on conditions, not on the battery's level.

This module reads no clock and touches no file. It gives nothing when a
figure it needs has not been measured, because a sum with a load missing
would read as a smaller day.
"""

import datetime

from monitoring.control import decide

#: The sampling step, in seconds.
STEP = 300.0


def _figure(results, output, condition):
    figures = (results or {}).get(output)
    if not isinstance(figures, dict):
        return None
    figure = figures.get(condition)
    if figure is None:
        # Only one of day and night measured: it stands for both, so the
        # estimate reads low when only a day figure exists and high when only
        # a night one does.
        others = [figures[key] for key in ("day", "night")
                  if isinstance(figures.get(key), dict)]
        figure = others[0] if len(others) == 1 else None
    if not isinstance(figure, dict) or not isinstance(
            figure.get("amps"), (int, float)):
        return None
    return float(figure["amps"])


def _instants(local_now):
    """The sample moments of the local day, as aware datetimes, and the
    hours one sample stands for. Counted on the real clock, so a day the
    clocks change on has its 23 or 25 hours."""
    zone = local_now.tzinfo
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight.timestamp()
    following = datetime.datetime.combine(
        midnight.date() + datetime.timedelta(days=1), datetime.time(),
        tzinfo=zone).timestamp()
    count = int(round((following - start) / STEP))
    return [datetime.datetime.fromtimestamp(start + i * STEP, zone)
            for i in range(count)], STEP / 3600.0


def day_estimate(results, loads, local_now, suns, describe, skip=(),
                 undriven=()):
    """The fields to publish, or an empty dict when there is nothing honest
    to say.

    `results` is the meter's kept figures, `loads` the controller's load
    specs, `suns` the three-day list the loop builds, and `skip` the loads
    wired around their relay. `undriven` names the branches the node file turns
    off that run all day anyway. `describe` turns a list of ladder steps into
    their plain description.
    """
    base = (results or {}).get("base")
    if (not suns or not isinstance(base, dict)
            or not isinstance(base.get("amps"), (int, float))):
        return {}
    branches = sorted(
        name for name, load in loads.items()
        if load.get("type") == "dc_branch" and load.get("shed_ladder")
        and name not in skip)
    if not branches:
        return {}
    always = sorted(name for name in undriven
                    if name not in skip and name not in branches)
    figures = {}
    for name in branches + always:
        day = _figure(results, name, "day")
        night = _figure(results, name, "night")
        if day is None or night is None:
            return {}
        figures[name] = {"day": day, "night": night}

    ladders = {name: loads[name]["shed_ladder"]["tiers"] for name in branches}
    deepest = max(len(tiers) for tiers in ladders.values())
    instants, hours = _instants(local_now)
    today = suns[len(suns) // 2]
    rise, set_ = today["sunrise"], today["sunset"]

    totals = [float(base["amps"]) * hours * len(instants)
              for _ in range(deepest + 1)]
    for when in instants:
        night = when < rise or when > set_
        kind = "night" if night else "day"
        for name in always:
            for depth in range(deepest + 1):
                totals[depth] += figures[name][kind] * hours
        for name in branches:
            amps = figures[name][kind]
            tiers = ladders[name]
            for depth in range(deepest + 1):
                # A branch with fewer steps than the depth has them all.
                steps = tiers[:depth]
                if all(decide.permitted_at(step["schedule"], when, suns)
                       for step in steps):
                    totals[depth] += amps * hours

    out = {"est_ah_normal": round(totals[0], 3),
           "est_day_hours": round((set_ - rise).total_seconds() / 3600.0, 2)}
    for depth in range(1, deepest + 1):
        owner = next(name for name in branches
                     if len(ladders[name]) >= depth)
        out["est_ah_%d" % depth] = round(totals[depth], 3)
        out["est_text_%d" % depth] = describe(ladders[owner][:depth])
    return out

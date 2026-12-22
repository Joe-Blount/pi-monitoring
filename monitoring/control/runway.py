"""How far the bank gets through the next days of sun at each shed level.

The shed ladder reacts to the charge falling. This module looks ahead instead.
It takes the charge now, the radiation the forecast gives for the rest of today
and the days after, and what a day costs at each shed level, and works out the
lowest the charge reaches at each level. The lightest level that stays above
the floor with a margin is the one a stretch of poor sun calls for. When no
level does, the stretch ends in a shortfall whatever is shed, and the figure
says how deep it goes at the deepest level.

It only reports. Nothing here switches a load, and a node that wants the
figures acted on does that elsewhere. It reads no clock and touches no file.

The model is coarse on purpose. A day is two stretches, daylight and night.
Daylight adds the forecast's radiation scaled by what the panels give per
watt-hour per square metre, less a fixed loss each day for the light too weak
or too low to charge, and takes the level's load for those hours; a bank
that reaches full wastes the rest. Night takes the level's load. The charge
that counts is the one at each sunrise, because that is the lowest point of
each day. The figures are as good as the panel factor and the forecast, and
the charge is the bank's percentage applied to the bank's whole capacity, which
is right when the packs share one state of charge and approximate when they do
not.
"""

import datetime
import math

#: Days after today the projection reaches. The forecast driver is asked for
#: this many.
DAYS = 2


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def levels_from(estimate):
    """The cost in amp-hours of a whole day at each shed level, as a list
    indexed by level, or an empty list when the estimate does not have them.

    Level 0 is nothing shed. The list stops at the first level the estimate
    does not give.
    """
    out = []
    key = "est_ah_normal"
    while _finite(estimate.get(key)):
        out.append(float(estimate[key]))
        key = "est_ah_%d" % len(out)
    return out


def stretches(now, rise, set_, days):
    """The daylight and night stretches from `now` to the sunrise after the
    last day, as (kind, hours, day) triples, `day` counting from today and
    being -1 for the night before today's sunrise.

    `rise` and `set_` are today's sunrise and sunset. Each later day's are
    today's moved by whole days, which is within minutes at any latitude and
    is what a projection this coarse can use.
    """
    one = datetime.timedelta(days=1)
    out = []
    if now < rise:
        # The night before today's sunrise has no day of its own.
        out.append(("night", (rise - now).total_seconds() / 3600.0, -1))
    for day in range(days + 1):
        start, stop = rise + day * one, set_ + day * one
        following = rise + (day + 1) * one
        begin = max(now, start)
        if stop > begin:
            out.append(("day", (stop - begin).total_seconds() / 3600.0, day))
        begin = max(now, stop)
        if following > begin:
            out.append(("night", (following - begin).total_seconds() / 3600.0,
                        day))
    return out


def project(charge_pct, bank_ah, solar_ah, rate_ah, stretches_):
    """The charge in percent at each coming sunrise.

    `solar_ah` is the amp-hours the forecast gives each day, from today's
    remainder on. `rate_ah` is what a whole day costs at the level. The charge
    is held between empty and full at the end of each stretch, so a stretch
    that would run it empty reads as empty.
    """
    charge = bank_ah * charge_pct / 100.0
    points = []
    for kind, hours, day in stretches_:
        load = rate_ah * hours / 24.0
        if kind == "day":
            # All of a day's solar lands in its one daylight stretch. For
            # today it is only what is still to come.
            charge = min(bank_ah, charge + solar_ah[day] - load)
        else:
            charge -= load
            points.append(max(0.0, 100.0 * charge / bank_ah))
        charge = max(0.0, charge)
    return points


def lowest(points):
    return min(points) if points else None


def plan(spec, charge_pct, forecast, estimate, now, rise, set_):
    """The fields to publish, or an empty dict when there is nothing honest
    to say.

    `spec` is the node's runway block. `forecast` is the forecast device's
    fields, and `estimate` the controller's day estimate fields. A missing
    figure gives nothing, because a projection over fewer days or with a level
    left out would read as a better outcome than the forecast gives.
    """
    rates = levels_from(estimate)
    if not rates:
        return {}
    left = forecast.get("left_today_wh_m2")
    whole = forecast.get("today_wh_m2")
    wh = [left] + [forecast.get("day%d_wh_m2" % day)
                   for day in range(1, DAYS + 1)]
    if not all(_finite(value) for value in wh + [whole]):
        return {}
    bank = spec["bank_ah"]
    volts = spec["volts"]
    # Today's loss falls on the hours already gone as well, so only the share
    # of the day still to come is taken from what is left of it.
    share = min(1.0, left / whole) if whole > 0 else 0.0
    loss = spec["panel_loss_wh_per_day"]
    solar_ah = [max(0.0, spec["panel_wh_per_wh_m2"] * value
                    - loss * (share if day == 0 else 1.0)) / volts
                for day, value in enumerate(wh)]
    legs = stretches(now, rise, set_, DAYS)

    lows = [lowest(project(charge_pct, bank, solar_ah, rate, legs))
            for rate in rates]
    if any(low is None for low in lows):
        return {}
    wanted = spec["floor_pct"] + spec["margin_pct"]
    pick = next((level for level, low in enumerate(lows) if low >= wanted),
                None)
    chosen = len(rates) - 1 if pick is None else pick
    fields = {"runway_ok": 1.0,
              "runway_charge_pct": float(charge_pct),
              "runway_shortfall": 1.0 if pick is None else 0.0,
              "runway_pick": float(chosen),
              "runway_pick_text": (estimate.get("est_text_%d" % chosen)
                                   if chosen else "Nothing shed")}
    for level, low in enumerate(lows):
        name = "normal" if level == 0 else str(level)
        fields["runway_low_pct_%s" % name] = round(low, 1)
    for day, value in enumerate(solar_ah):
        fields["runway_solar_ah_%d" % day] = round(value, 1)
    return fields

"""A small web page to force this node's loads on or off, or to pin, floor or
cap a sheddable load at one of its levels.

The page is a second door to the switches file, not a second controller. It
reads what the loop published and what the collectors cached, and it changes
only the switches, through monitoring/control/override.py, exactly as
`control override` and `control shedding` do. It can do nothing the command
line cannot.

It runs in a process of its own, started by systemd when a connection comes
in and gone two minutes after the last request, so a fault here cannot stop
the loop and the page costs no memory between uses.

It has no login. Only a client on the tailnet or the site's own network gets
an answer, which is the same gate SSH on these machines has. A POST must also
come from the page itself, so another web site open in the same phone browser
cannot send a force.
"""

import datetime
import html
import http.server
import ipaddress
import json
import math
import os
import socket
import sys
import time
import urllib.parse

from monitoring import config, duration
from monitoring import drivers as driver_registry
from monitoring.control import guard as guard_zone
from monitoring.control import (absorption, balance, clock, files, levels,
                                location, modes, override, spec)

#: The durations the page offers. The page refuses any other, so what it can
#: set stays as small as what it shows.
DURATIONS = ("5m", "15m", "1h", "4h", "12h", "1d", "7d")

#: The run lengths offered for irrigation. The load's own limits cut a run
#: shorter whatever is asked.
RUN_DURATIONS = ("5m", "15m", "30m", "45m")

#: How long the process waits for a request before it exits.
IDLE_SECONDS = 120.0

#: A reading of the panel voltage, shown at the top beside the charge.
PANEL_FIELD = "pv_volts"

STYLE = """
body{font-family:system-ui,sans-serif;margin:0 auto;max-width:40rem;
padding:1rem;background:#fff;color:#111}
@media (prefers-color-scheme:dark){body{background:#111;color:#eee}
.load{border-color:#444}}
h1{font-size:1.3rem}.warn{background:#c62828;color:#fff;padding:.6rem}
.error{background:#ef6c00;color:#fff;padding:.6rem}
.notice{background:#1565c0;color:#fff;padding:.6rem}
.load{border:1px solid #ccc;border-radius:.4rem;padding:.6rem;margin:.6rem 0}
.on{color:#2e7d32;font-weight:bold}.off{color:#c62828;font-weight:bold}
button,select,input{font-size:1rem;padding:.4rem;margin:.2rem 0}
.muted{opacity:.7;font-size:.9rem}
.preview{background:#e8f0fe;color:#111;padding:.4rem;border-radius:.3rem;margin:.3rem 0}
@media (prefers-color-scheme:dark){.preview{background:#1d2b44;color:#eee}}
"""


class Paths:
    """Where the page reads and writes. Each one can be moved for a test."""

    def __init__(self, node, switches=None, published=None, readings=None,
                 boot=None, high_water=None, balance=None):
        self.node = node
        self.switches = switches
        self.published = published or files.PUBLISHED
        self.readings = readings
        self.boot = boot
        self.high_water = high_water
        self.balance = balance or files.BALANCE


#: The client ranges the page answers: loopback, the private ranges of a
#: site network, link-local, and the tailnet. Named one by one, because a
#: test such as "not global" also passes ranges that reach the internet
#: through a relay.
ALLOWED_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "169.254.0.0/16", "100.64.0.0/10", "::1/128", "fc00::/7", "fe80::/10"))

#: How long one connection may take to send its request.
REQUEST_SECONDS = 10


def _address(text):
    try:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def allowed_client(address):
    """Whether a client address may use the page."""
    ip = _address(address)
    return ip is not None and any(ip in net for net in ALLOWED_NETWORKS)


def allowed_host(host):
    """Whether the Host a browser sent names this machine.

    An address the page answers, this machine's own name, or a tailnet name.
    Any other name can be a site that points its name at this machine after
    the browser has loaded it, and then its own page would pass the check
    that a change comes from the same host.
    """
    if not host:
        return False
    name = urllib.parse.urlsplit("//" + host).hostname or ""
    if allowed_client(name):
        return True
    own = socket.gethostname().lower().split(".")[0]
    return (name in (own, own + ".local", "localhost")
            or name.endswith(".ts.net"))


def _age_text(seconds):
    if seconds is None or not math.isfinite(seconds):
        return "age unknown"
    if seconds < 90:
        return "%d s old" % seconds
    if seconds < 5400:
        return "%d min old" % (seconds // 60)
    return "%.1f h old" % (seconds / 3600)


def _local(epoch, zone, now=None):
    """A local time, with only the hour when it falls on today's date."""
    if zone is None:
        return "at an hour this machine cannot place"
    when = datetime.datetime.fromtimestamp(epoch, zone)
    if (now is not None and when.date()
            == datetime.datetime.fromtimestamp(now, zone).date()):
        return when.strftime("%H:%M")
    return when.strftime("%a %Y-%m-%d %H:%M")


class View:
    """Everything one page shows, read fresh for each request."""

    def __init__(self, paths):
        self.paths = paths
        self.problems = []
        self.node = None
        self.loads = {}
        #: Each relay a person can force, and how the page offers it: "run"
        #: for an irrigation load, "inverter" for its inverter alone, and
        #: "plain" for every other load.
        self.rows = {}
        #: The load each relay belongs to, by relay name.
        self.row_load = {}
        #: The levels an operator can hold each sheddable load at, by relay
        #: name, as (level, words).
        self.levels = {}
        #: The loads that can go off with others, which the page offers a box
        #: for.
        self.auto_off = {}
        #: The low-battery guard's settings, or None when the node has none.
        self.guard = None
        #: The top balance block, or None when the node has none.
        self.balance = None
        #: The absorption time manager's block, or None when the node has
        #: none, and whether its switch reads on.
        self.absorption = None
        self.absorption_enabled = False
        #: Loads the node file declares but turns off, shown without buttons.
        self.disabled = []
        try:
            self.node = config.load(paths.node,
                                    known_drivers=driver_registry.names())
            self.loads = spec.load_control(self.node)
            self.guard = spec.load_guard(self.node)
            self.balance = spec.load_balance(self.node, self.loads)
            self.absorption = spec.load_absorption(self.node, self.loads)
            for load in self.loads.values():
                for output, _, _ in spec.outputs(load):
                    self.row_load[output] = load
                    if load.get("auto_off"):
                        self.auto_off[output] = load["auto_off"]
                    if load["type"] != "sequenced_ac":
                        self.rows[output] = "plain"
                        if load.get("shed_ladder"):
                            self.levels[output] = levels.choices(
                                load["shed_ladder"])
                    elif output == load["name"]:
                        self.rows[output] = "run"
                    else:
                        self.rows[output] = "inverter"
            raw = self.node.control.get("loads") or {}
            self.disabled = sorted(
                str(name) for name in raw
                if isinstance(raw[name], dict) and name not in self.loads
                and raw[name].get("enabled", True) is False)
        except (config.ConfigError, spec.SpecError) as exc:
            self.problems.append("The node file cannot be read: %s" % exc)
        try:
            self.zone = location.read()["zone"]
        except location.LocationError:
            self.zone = None
        self.switches = files.read_switches(paths.switches)
        if self.absorption is not None:
            self.absorption_enabled = absorption.read_enabled(
                self.absorption["switch_file"])
        self.readings = files.read_readings(paths.readings,
                                            this_boot=paths.boot)
        self.published, self.published_age = self._published()
        self.fields = (files.read_json(paths.published) or {}).get(
            "fields") or {}
        self.last_balance = None
        self.push_state, self.push_end = balance.NONE, None
        self.trusted = False
        if self.balance is not None:
            self.last_balance = files.read_balance(paths.balance)[
                "last_balance_time"]
            self.trusted = bool(clock.assess_here(paths.high_water))
            if self.balance["push"] is not None:
                self.push_state, self.push_end = balance.push_status(
                    self.switches["balance_push"], self.last_balance,
                    time.time(), self.trusted,
                    self.balance["push"]["longest"])

    def guard_state(self):
        """The guard's zone as the controller last published it: 0 open, 1
        limited, 2 closed. A node with a guard whose controller has not
        published one is closed, since an unknown charge is a low one. A node
        with no guard is always open."""
        if self.guard is None:
            return guard_zone.OPEN
        value = self.fields.get("guard_zone")
        stale = self.published_age is None or self.published_age > (
            self.stale_after())
        if stale or isinstance(value, bool) or value not in (0, 1, 2):
            return guard_zone.CLOSED
        return int(value)

    def scale(self, name):
        """The levels a load can be set to, in order of how much it runs: a
        pair of (value, words) from always on to off. A value is "on", "off"
        or the number of a ladder level."""
        steps = [(level, words) for level, words in self.levels.get(name, ())
                 if words != levels.describe(
                     [{"schedule": {"type": "never"}}])]
        return [("on", "Always on")] + steps + [("off", "Off")]

    def _published(self):
        record = files.read_json(self.paths.published)
        if not record:
            return {}, None
        boot = self.paths.boot or files.boot_id()
        stamp = record.get("monotonic")
        if (not boot or record.get("boot_id") != boot
                or isinstance(stamp, bool)
                or not isinstance(stamp, (int, float))):
            return record.get("loads") or {}, None
        return (record.get("loads") or {},
                max(0.0, files.monotonic() - float(stamp)))

    def hold_words(self, name, entry):
        """What a stored force says, in the words a person reads."""
        if entry.get("force") != "level":
            return str(entry["force"])
        load = self.row_load.get(name)
        words = None
        if load is not None and load.get("shed_ladder"):
            words = levels.held_words(entry.get("level"),
                                      load["shed_ladder"]["tiers"])
        return words or "a level this load does not have"

    @staticmethod
    def hold_verb(entry):
        """How a stored force reads: forced, pinned, kept at least, limited."""
        if entry.get("force") != "level":
            return "Forced"
        return {"at_least": "Kept at least at", "at_most": "Limited to"}.get(
            entry.get("bound"), "Pinned to")

    def stale_after(self):
        interval = 30.0
        if self.node is not None:
            try:
                interval = duration.seconds(
                    self.node.control.get("loop_interval", 30))
            except duration.DurationError:
                pass
        return 3 * interval + 30

    def headline(self):
        """The readings the loads decide on, and the panel voltage."""
        wanted = []
        raw = (self.node.control.get("loads") or {}) if self.node else {}
        for name in sorted(self.loads):
            block = raw.get(name) or {}
            # A fan names its source at the top; a shed load names it in
            # its ladder.
            sources = [block.get("source"),
                       (block.get("shed_ladder") or {}).get("source")]
            if isinstance(block.get("sources"), dict):
                sources.extend(block["sources"].values())
            for source in sources:
                if isinstance(source, dict) and source.get("device"):
                    pair = (source["device"], source.get("field"))
                    if pair not in wanted:
                        wanted.append(pair)
        for device in sorted(self.readings):
            if PANEL_FIELD in self.readings[device]["fields"]:
                wanted.append((device, PANEL_FIELD))
        out = []
        for device, field in wanted:
            reading = self.readings.get(device)
            value = (reading or {}).get("fields", {}).get(field)
            out.append((device, field, value,
                        reading["age_seconds"] if reading else None))
        return out


BOUNDS = (("exactly", "Pin to"), ("at_least", "Keep at least"),
          ("at_most", "Limit to"))

FULL = "full"


def _longest(view, adds, until_full=False):
    """The most an override may last, in seconds: one that can add load, or
    one that only reduces load. None for no limit, which only an override
    that reduces load on a node with no guard has, and then not one held
    until the bank reads full, which needs an end of its own."""
    if view.guard:
        return view.guard["max_duration" if adds else "max_shed_duration"]
    if adds:
        return override.LONGEST_ADDING
    return override.LONGEST_SHED if until_full else None


def refuse_on_untrusted_clock(high_water_path=None):
    """Refuse an override whose end time needs a clock this machine does not
    trust. A force off and the shedding switch are never refused: shedding
    load is the safe direction, and the controller holds a force off while
    the clock is untrusted."""
    trust = clock.assess_here(high_water_path)
    if not trust:
        raise override.OverrideError(
            "The clock on this machine is not trusted (%s), so an end time "
            "cannot be placed. Only a force off can be set until the clock "
            "is trusted." % trust.reason)


def _minutes(seconds):
    return "%d min" % max(1, round(seconds / 60.0))


def _guard_banner(view):
    """What the low-battery guard allows, said once at the top."""
    if view.guard is None:
        return []
    state = view.guard_state()
    if state == guard_zone.OPEN:
        return []
    charge = view.fields.get("guard_charge_pct")
    where = ("" if charge is None or view.published_age is None
             or view.published_age > view.stale_after()
             else "Battery is at %.0f%%. " % charge)
    if state == guard_zone.CLOSED:
        if charge is None:
            where = "There is no fresh charge reading, so the battery counts as low. "
        return ["<p class=warn>%sOverrides that add load are off. Limits still "
                "work.</p>" % esc_text(where)]
    left = view.fields.get("guard_brief_left_seconds") or 0
    wait = view.fields.get("guard_brief_wait_seconds") or 0
    text = ("%sOverrides that add load are off, except one brief override of "
            "%s." % (where, _minutes(view.guard["brief"])))
    if left > 0:
        text += " One is running, %s left." % _minutes(left)
    elif wait > 0:
        text += " The next one can start in %s." % _minutes(wait)
    return ["<p class=error>%s</p>" % esc_text(text)]


def esc_text(text):
    return html.escape(text)


def _hours_text(seconds):
    hours, rest = divmod(int(max(0, seconds)) // 60, 60)
    return "%d h %02d min" % (hours, rest) if hours else "%d min" % rest


def push_cut_words(push, name):
    """What a page says of an override that a running push cuts back."""
    if push["limit"][name]["level"] is None:
        return ("The push to top balance keeps %s off until it ends. This "
                "override does not run it until then." % name)
    return ("The push to top balance holds %s to %s until it ends. This "
            "override runs it no more than that until then."
            % (name, push["limit"][name]["words"][:1].lower()
               + push["limit"][name]["words"][1:]))


def _balance_section(view, now):
    """When the pack last reached top balance, whether one is due, what the
    cells read, and the push, with its button."""
    block = view.balance
    if block is None:
        return []
    esc = html.escape
    parts = ["<div class=load><b>Top balance</b>"]
    last = view.last_balance
    if last is None:
        parts.append("<div>None recorded. A top balance is due.</div>")
    else:
        when = "Last reached %s" % _local(last, view.zone, now)
        if view.trusted:
            when += ", %.1f days ago. %s" % (
                max(0.0, (now - last) / 86400.0),
                "A top balance is due." if balance.balance_due(last, now)
                else "Not due yet.")
        else:
            when += ". The clock is not trusted, so whether one is due "
            when += "cannot be told."
        parts.append("<div>%s</div>" % esc(when))
    fresh = (view.published_age is not None
             and view.published_age <= view.stale_after())
    high = view.fields.get("balance_cell_max_volts")
    spread = view.fields.get("balance_cell_spread_volts")
    if fresh and high is not None and spread is not None:
        parts.append(
            "<div>Highest cell <b>%.3f V</b>, spread <b>%.0f mV</b> "
            "<span class=muted>(target: at least %.2f V and under %.0f mV, "
            "for %s)</span></div>" % (
                high, spread * 1000.0, block["top_volts"],
                block["spread_below"] * 1000.0, _hours_text(block["hold"])))
        left = view.fields.get("hold_remaining_s") or 0
        if left > 0:
            parts.append("<div>Holding at the top: %s to go.</div>"
                         % esc(_hours_text(left)))
        elif view.fields.get("balance_hold_done"):
            parts.append("<div>The cells held at the top for the whole hold, "
                         "and still do.</div>")
    else:
        parts.append("<div class=muted>No fresh cell reading from the "
                     "controller.</div>")
    push = block["push"]
    if push is not None:
        if view.push_state == balance.RUNNING:
            left = ""
            if view.trusted:
                left = ", %s left" % _hours_text(view.push_end - now)
            parts.append(
                "<form method=post action=/balance><b>Push to top balance is "
                "on</b>, until %s%s. <button name=state value=stop>Stop the "
                "push</button></form>"
                % (esc(_local(view.push_end, view.zone, now)), esc(left)))
            parts.append("<div class=muted>It holds back: %s. It ends at top "
                         "balance. Then the overrides and auto off apply as "
                         "they stand.</div>"
                         % esc("; ".join(balance.describe(push))))
        else:
            parts.append(
                "<form method=post action=/balance>Push to top balance is "
                "<b>off</b>. <button name=state value=start>Start the "
                "push</button></form>")
            if (view.trusted and last is not None
                    and not balance.balance_due(last, now)):
                parts.append("<div>No top balance is due yet. A push "
                             "started before one is due still holds load "
                             "back until the pack reaches one.</div>")
            parts.append("<div class=muted>A push holds back: %s. It ends "
                         "at top balance, or after %s.</div>"
                         % (esc("; ".join(balance.describe(push))),
                            esc(override._span(push["longest"]))))
    parts.append("</div>")
    return parts


def _absorption_section(view):
    """The charger's absorption time manager: its switch, what it does, and
    what the controller last published about it."""
    block = view.absorption
    if block is None:
        return []
    esc = html.escape
    settings = block["settings"]
    parts = [
        "<div class=load><b>Charger absorption time</b>",
        "<form method=post action=/absorption><label><input type=checkbox "
        "name=state value=on%s onchange='this.form.submit()'> Set the "
        "absorption time</label><noscript> <button>Save</button></noscript>"
        "</form>" % (" checked" if view.absorption_enabled else ""),
        "<div class=muted>While this is ticked, the controller asks the "
        "charger for %s of absorption while the pack reads under %g%% or a "
        "top balance is due or a push to top balance runs, and for %s once it "
        "reads %g%% or more with none due. Untick it to stop: no request is left after that, and one that "
        "waits is withdrawn. The charger keeps the last time it was given. "
        "The controller never changes a voltage.</div>" % (
            esc(override._span(settings["long_hours"] * 3600)),
            settings["short_at_pct"],
            esc(override._span(settings["short_hours"] * 3600)),
            settings["short_at_pct"])]
    fresh = (view.published_age is not None
             and view.published_age <= view.stale_after())
    reason = view.fields.get("absorption_reason")
    if fresh and isinstance(reason, str):
        target = view.fields.get("absorption_target_hours")
        held = view.fields.get("absorption_charger_hours")
        words = ["Target <b>%s</b>." % esc(override._span(target * 3600))
                 if isinstance(target, (int, float)) else "No target yet."]
        if isinstance(held, (int, float)):
            words.append("The charger holds <b>%.2f h</b>, %s." % (
                held, "in step" if view.fields.get("absorption_in_sync")
                else "not in step"))
        else:
            words.append("No reading from the charger.")
        parts.append("<div>%s <span class=muted>(%s)</span></div>"
                     % (" ".join(words), esc(reason)))
    else:
        parts.append("<div class=muted>No fresh word from the controller "
                     "about the absorption time.</div>")
    parts.append("</div>")
    return parts


PREVIEW_SCRIPT = """
function preview(form){
 var tier=form.dataset.tier, rank=JSON.parse(form.dataset.rank),
  names=JSON.parse(form.dataset.names), mode=form.mode.value,
  level=form.level.value, out=form.querySelector('.preview'),
  verbs={exactly:'Pin to',at_least:'Keep at least',at_most:'Limit to'};
 var want=rank[level], base=tier===''?null:Number(tier), eff;
 if(base===null){out.textContent='The battery level is not known.';return;}
 eff=mode==='exactly'?want:mode==='at_least'?Math.min(base,want):Math.max(base,want);
 var asked=verbs[mode]+' '+names[level]+': ';
 function name(r){for(var k in rank){if(rank[k]===r)return names[k];}
  return 'a deeper level';}
 out.textContent=asked+(eff===base?'no change; the battery already gives '+name(base)+'.'
  :'the load runs '+name(eff)+(eff<base?' (more power use).':' (less power use).'));
}
document.querySelectorAll('form[data-rank]').forEach(function(f){
 f.addEventListener('change',function(){preview(f)});preview(f);});
"""


def render(view, message=None, notice=None):
    esc = html.escape
    parts = ["<!doctype html><html lang=en><head><meta charset=utf-8>",
             "<meta name=viewport content='width=device-width,"
             "initial-scale=1'><title>Load overrides</title>",
             "<style>%s</style></head><body>" % STYLE]
    title = "Load overrides"
    if view.node is not None:
        title = "%s %s: load overrides" % (view.node.site, view.node.node)
    parts.append("<h1>%s</h1>" % esc(title))
    if message:
        parts.append("<p class=error>%s</p>" % esc(message))
    if notice:
        parts.append("<p class=notice>%s</p>" % esc(notice))
    for problem in view.problems:
        parts.append("<p class=error>%s</p>" % esc(problem))

    if view.published_age is None or view.published_age > view.stale_after():
        parts.append(
            "<p class=warn>The controller has not published in the last %d s. It is "
            "possibly not running. A force has no effect until it runs, and "
            "every load stays at its fail-safe.</p>" % view.stale_after())
    else:
        parts.append("<p class=muted>Controller published %s.</p>"
                     % _age_text(view.published_age))

    parts.extend(_guard_banner(view))

    for device, field, value, age in view.headline():
        shown = "no reading" if value is None else "%g" % value
        parts.append("<div>%s %s: <b>%s</b> <span class=muted>(%s)</span>"
                     "</div>" % (esc(device), esc(field), esc(shown),
                                 _age_text(age)))

    shedding = view.switches["shedding_enabled"]
    if not shedding and view.guard_state() != guard_zone.OPEN:
        parts.append("<p class=error>The switch says shedding is off, but the "
                     "controller reads it as on while the battery is low. "
                     "While no charge reading is fresh, it keeps the switch "
                     "as it was.</p>")
    parts.append(
        "<form method=post action=/shedding><p>Shedding is <b>%s</b>. "
        "<button name=state value=%s>Turn shedding %s</button></p></form>"
        % ("on" if shedding else "off", "off" if shedding else "on",
           "off" if shedding else "on"))
    now = time.time()
    parts.extend(_balance_section(view, now))
    parts.extend(_absorption_section(view))
    push = (view.balance["push"] if view.push_state == balance.RUNNING
            else None)

    def choices(durations):
        return "".join("<option>%s</option>" % d for d in durations) + (
            "<option value=until>until</option>")

    def force_form(name, durations, state, label):
        return ("<form method=post action=/force><input type=hidden "
                "name=load value='%s'><select name=for>%s</select> "
                "<input type=datetime-local name=until> <button name=state "
                "value=%s>%s</button></form>"
                % (esc(name, quote=True), choices(durations), state, label))

    def band_form(name, steps, tier):
        ranks = {str(value): (0 if value == "on" else 1000 if value == "off"
                              else value) for value, _ in steps}
        names = {str(value): words for value, words in steps}
        modes_html = "".join("<option value=%s>%s</option>" % (value, label)
                             for value, label in BOUNDS)
        levels_html = "".join(
            "<option value=%s>%s</option>" % (esc(str(value), quote=True),
                                              esc(words))
            for value, words in steps)
        durations = choices(DURATIONS)
        if view.node is not None and "resync" in view.node.control:
            durations = durations.replace(
                "<option value=until>", "<option value=%s>until the bank "
                "reads full</option><option value=until>" % FULL)
        return ("<form method=post action=/band data-tier='%s' "
                "data-rank='%s' data-names='%s'><input type=hidden "
                "name=load value='%s'><select name=mode>%s</select> "
                "<select name=level>%s</select> for <select name=for>%s"
                "</select> <input type=datetime-local name=until> "
                "<div class=preview></div><button>Apply</button></form>"
                % ("" if tier is None else int(tier),
                   esc(json.dumps(ranks), quote=True),
                   esc(json.dumps(names), quote=True),
                   esc(name, quote=True), modes_html, levels_html, durations))

    for name in sorted(view.rows):
        kind = view.rows[name]
        published = view.published.get(name)
        if not isinstance(published, dict):
            published = {}
        powered = published.get("powered")
        state = ("unknown" if powered is None
                 else "on" if powered else "off")
        parts.append("<div class=load><b>%s</b>: <span class=%s>%s</span>"
                     % (esc(name), state, state))
        entry = view.switches["loads"].get(name)
        expires = (entry.get("expires_epoch") if isinstance(entry, dict)
                   else None)
        forced = (isinstance(entry, dict)
                  and entry.get("force") in override.FORCES
                  and not isinstance(expires, bool)
                  and isinstance(expires, (int, float)) and expires > now)
        lines = modes.describe(
            view.row_load[name], name, view.published, view.readings,
            view.switches["shedding_enabled"], forced=forced)
        plan = lines.plan
        if kind == "run" and "amp_hours_today" in published:
            parts.append("<div class=muted>Today: %.1f Ah, %d failed "
                         "starts</div>" % (
                             published["amp_hours_today"],
                             published.get("failed_starts_today", 0)))
        if kind == "run" and published.get("locked_out"):
            parts.append(
                "<form method=post action=/clear-lockout><input type=hidden "
                "name=load value='%s'><b>Locked out</b> "
                "<button>Clear lockout</button></form>"
                % esc(name, quote=True))
        # Clear is offered for every stored force, past its expiry too. A
        # controller whose clock it does not trust can still hold one.
        if isinstance(entry, dict) and entry.get("force") in override.FORCES:
            expires = entry.get("expires_epoch")
            if isinstance(expires, bool) or not isinstance(
                    expires, (int, float)):
                when = "with no readable expiry"
            elif expires > now:
                when = "until %s" % _local(expires, view.zone, now)
            else:
                when = "expired %s" % _local(expires, view.zone, now)
            parts.append(
                "<form method=post action=/clear><input type=hidden name=load"
                " value='%s'>%s <b>%s</b> %s <button>%s</button></form>"
                % (esc(name, quote=True),
                   view.hold_verb(entry),
                   esc(view.hold_words(name, entry)), esc(when),
                   "Stop" if kind == "run" and entry["force"] == "on"
                   else "Clear"))
        if forced and not lines.beats_force:
            plan = "Then: %s. %s" % (lines.mode[:1].lower() + lines.mode[1:],
                                     plan)
        else:
            parts.append("<div><b>%s</b></div>" % esc(lines.mode))
        parts.append("<div class=muted>%s</div>" % esc(plan))
        if name in view.auto_off:
            rule = view.auto_off[name]
            parts.append(
                "<form method=post action=/auto-off><input type=hidden "
                "name=load value='%s'><label><input type=checkbox name=state "
                "value=on%s onchange='this.form.submit()'> Auto off</label>"
                "<noscript> <button>Save</button></noscript>"
                "<div class=muted>Off while %s are off for more than %s, from "
                "%s after the last goes off to %s before the first returns."
                "</div></form>"
                % (esc(name, quote=True),
                   " checked" if view.switches["auto_off"].get(name) else "",
                   esc(" and ".join(rule["follows"])),
                   esc(override._span(rule["min_gap"])), esc(override._span(rule["lead"])),
                   esc(override._span(rule["lead"]))))
        if push is not None and name in push["limit"]:
            parts.append("<div class=muted>Held back by the push to top "
                         "balance until it ends: %s.</div>"
                         % esc(balance.limit_words(push, name)))
            if forced and balance.cuts(push["limit"][name]["level"], entry):
                parts.append("<div class=notice>%s</div>"
                             % esc(push_cut_words(push, name)))
        elif push is not None and name in push["auto_off"]:
            parts.append("<div class=muted>On auto off while the push to "
                         "top balance runs. A force on still runs it."
                         "</div>")
        if lines.why:
            parts.append("<div class=muted>Why: %s</div>" % esc(lines.why))
        if kind == "run":
            parts.append(force_form(name, RUN_DURATIONS, "on", "Run"))
            parts.append(force_form(name, DURATIONS, "off", "Keep off"))
        else:
            if view.levels.get(name):
                level = published.get("shed_level")
                # With shedding off the battery gives the load every hour,
                # unless the guard is blocking, which reads shedding as on.
                if not shedding and view.guard_state() == guard_zone.OPEN:
                    level = 0
                parts.append(band_form(name, view.scale(name), level))
            else:
                parts.append(force_form(name, DURATIONS, "on", "Force on"))
                parts.append(force_form(name, DURATIONS, "off", "Force off"))
        parts.append("</div>")
    for name in view.disabled:
        parts.append("<div class=load><b>%s</b>: not controlled"
                     "<div><b>Turned off in settings</b></div>"
                     "<div class=muted>The controller leaves this relay "
                     "released.</div></div>"
                     % esc(name))
    if view.rows:
        parts.append("<form method=post action=/clear-all><button>Clear all "
                     "overrides</button></form>")
        parts.append("<p class=muted>The cell voltage floor beats every "
                     "override. Overrides that add load are refused while "
                     "the battery is low.</p>")
    if view.zone is None:
        parts.append("<p class=muted>The location file cannot be read, so a "
                     "local time cannot be placed.</p>")
    if any(view.levels.get(name) for name in view.rows):
        parts.append("<script>%s</script>" % PREVIEW_SCRIPT)
    parts.append("</body></html>")
    return "".join(parts)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "control-page"
    paths = None
    # Server is one request at a time, so a client that connects and sends
    # nothing must not hold it.
    timeout = REQUEST_SECONDS

    def log_message(self, form, *args):
        pass

    def _refuse_client(self):
        if not allowed_client(self.client_address[0]):
            self._send(403, "text/plain", "This page answers only the "
                                          "tailnet and the site network.\n")
            return True
        if not allowed_host(self.headers.get("Host")):
            self._send(403, "text/plain", "Open this page by the machine's "
                                          "address or tailnet name.\n")
            return True
        return False

    def _send(self, status, kind, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _page(self, status=200, message=None, notice=None):
        self._send(status, "text/html",
                   render(View(self.paths), message, notice))

    def do_GET(self):
        if self._refuse_client():
            return
        if urllib.parse.urlsplit(self.path).path != "/":
            self._send(404, "text/plain", "not found\n")
            return
        self._page()

    def _same_origin(self):
        host = self.headers.get("Host")
        source = self.headers.get("Origin") or self.headers.get("Referer")
        if not host or not source:
            return False
        return urllib.parse.urlsplit(source).netloc == host

    def do_POST(self):
        if self._refuse_client():
            return
        if not self._same_origin():
            self._send(403, "text/plain", "A change must come from this "
                                          "page.\n")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        form = urllib.parse.parse_qs(
            self.rfile.read(min(max(length, 0), 4096)).decode(
                "utf-8", "replace"))

        def field(name):
            return (form.get(name) or [""])[0]

        action = urllib.parse.urlsplit(self.path).path
        try:
            note = self._apply(action, field)
        except override.OverrideError as exc:
            self._page(400, str(exc))
            return
        except LookupError:
            self._send(404, "text/plain", "not found\n")
            return
        self._log_change(action, field)
        if note:
            # Saved, but not as asked: say so on the page rather than
            # redirecting past the explanation.
            self._page(200, notice=note)
            return
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _log_change(self, action, field):
        """One line on the error output, which the journal keeps, for each
        change saved: who asked and what. The form holds nothing secret."""
        def clean(text):
            return "".join(c if c.isprintable() and c != " " else "_"
                           for c in text)[:40]
        asked = " ".join("%s=%s" % (key, clean(field(key)))
                         for key in ("load", "state", "mode", "level", "for",
                                     "until")
                         if field(key))
        sys.stderr.write("control-page: %s %s %s\n" % (
            self.client_address[0], action, asked))
        sys.stderr.flush()

    def _apply(self, action, field):
        """Carry out a request. Returns a sentence when what was saved is
        not what was asked for, or None."""
        path = self.paths.switches
        view = View(self.paths)
        if action == "/shedding":
            if field("state") not in override.STATES:
                raise override.OverrideError("shedding is 'on' or 'off'")
            if (field("state") == "off"
                    and view.guard_state() != guard_zone.OPEN):
                # Shedding off adds load, so it is refused as an override
                # that adds load is. The controller reads it as on anyway.
                raise override.OverrideError(
                    "The battery is low, so shedding cannot be switched off.")
            override.set_shedding(field("state") == "on", path=path)
            return
        if action == "/clear-all":
            override.clear_all(path=path)
            return
        if action == "/balance":
            return self._balance(view, field("state"), path)
        if action == "/absorption":
            return self._absorption(view, field("state"))
        name = field("load")
        if name not in view.rows:
            raise override.OverrideError("%r is not a load on this node"
                                         % name)
        if action == "/clear":
            override.clear(name, path=path)
            return
        if action == "/auto-off":
            override.set_auto_off(name, field("state") == "on", path=path,
                                  known=set(view.auto_off))
            return
        if action == "/clear-lockout":
            if view.rows[name] != "run":
                raise override.OverrideError("%r has no lockout" % name)
            override.clear_lockout(name, time.time(), path=path)
            return
        if action not in ("/force", "/hold", "/band"):
            raise LookupError(action)

        # What is being asked for: a force, or a level held in some way.
        bound = "exactly"
        if action == "/force":
            state, level = field("state"), None
            if state not in override.STATES:
                raise override.OverrideError("a force is 'on' or 'off'")
        elif action == "/hold":
            state, level = "level", self._level(view, name, field("level"))
        else:
            bound = field("mode")
            if bound not in override.BOUNDS:
                raise override.OverrideError(
                    "choose to pin, keep at least or limit")
            state, level = self._band(view, name, bound, field("level"))
        if state != "off":
            refuse_on_untrusted_clock(self.paths.high_water)
        offered = (RUN_DURATIONS if view.rows[name] == "run"
                   and state == "on" else DURATIONS)
        now = time.time()
        full = (action == "/band" and field("for") == FULL
                and "resync" in view.node.control)
        choice = field("for")
        adds = self._adds_load(view, name, state, level, bound)
        # A level held exactly that adds no load at the battery's level adds
        # load once the battery sheds deeper, so it lasts no longer than one
        # that adds load.
        lasting = adds or (state == "level" and bound == "exactly")
        if full:
            # As long as any override of its kind may last, and the bank
            # reading full ends it sooner.
            expires = now + _longest(view, lasting, until_full=True)
        elif choice == "until":
            if view.zone is None:
                raise override.OverrideError(
                    "the location file cannot be read, so a local time "
                    "cannot be placed; choose a duration")
            expires = override.expiry_until(field("until"), view.zone)
            if expires <= now:
                raise override.OverrideError("that time has already passed")
        elif choice in offered:
            expires = override.expiry_for(choice, now)
        else:
            raise override.OverrideError(
                "choose one of %s, or until" % ", ".join(offered))

        brief = False
        note = None
        if adds:
            zone = view.guard_state()
            if zone == guard_zone.CLOSED:
                raise override.OverrideError(
                    "The battery is low, so an override that adds load is "
                    "not allowed. A limit is.")
            if zone == guard_zone.LIMITED:
                wait = view.fields.get("guard_brief_wait_seconds") or 0
                if wait > 0:
                    raise override.OverrideError(
                        "The battery is low and the brief override was used "
                        "recently. The next one can start in %s."
                        % _minutes(wait))
                brief, full = True, False
                note = override.shorten(
                    expires, now, view.guard["brief"], adds,
                    "The battery is low, so an override that adds load "
                    "lasts at most %s")[1]
                expires = min(expires, now + view.guard["brief"])
        expires, longer = override.shorten(
            expires, now, _longest(view, lasting), lasting)
        note = note or longer
        if view.push_state == balance.RUNNING:
            # Saved as asked, but the push runs the load less than that
            # while it lasts. Said, so the override does not look ignored.
            push = view.balance["push"]
            if name in push["limit"] and balance.cuts(
                    push["limit"][name]["level"],
                    {"force": state, "level": level, "bound": bound,
                     "short": expires - now <= (balance.SHORT_SECONDS
                                                + balance.SHORT_SLACK)}):
                cut = push_cut_words(push, name)
                note = cut if note is None else "%s %s" % (note, cut)

        if state in override.STATES:
            override.force(name, state, expires, path=path,
                           known=set(view.rows), brief=brief, until_full=full)
        else:
            override.hold_level(
                name, level, expires, path=path,
                levels={row: {step for step, _ in steps}
                        for row, steps in view.levels.items()},
                bound=bound, brief=brief, until_full=full)
        return note

    def _balance(self, view, state, path):
        """Start or stop the push to top balance. Stopping is never refused:
        it only gives load back to the rules without the push."""
        if state == "stop":
            override.stop_push(path=path)
            return None
        if state != "start":
            raise override.OverrideError("a push is started or stopped")
        if view.balance is None or view.balance["push"] is None:
            raise override.OverrideError(
                "This node has no push to top balance.")
        # The end is a wall time, so it needs a clock this machine trusts.
        trust = clock.assess_here(self.paths.high_water)
        if not trust:
            raise override.OverrideError(
                "The clock on this machine is not trusted (%s), so the end "
                "of a push cannot be placed." % trust.reason)
        override.start_push(time.time(), view.balance["push"]["longest"],
                            path=path, last_balance_time=view.last_balance)
        return None

    @staticmethod
    def _absorption(view, state):
        """Turn the absorption time manager on or off. A ticked box sends
        on and an unticked one sends nothing, which is off. Off writes the
        switch and then withdraws the request that waits."""
        block = view.absorption
        if block is None:
            raise override.OverrideError(
                "This node has no absorption time manager.")
        if state not in ("on", "off", ""):
            raise override.OverrideError(
                "the absorption time manager is turned on or off")
        try:
            absorption.write_enabled(block["switch_file"], state == "on",
                                     block["request_file"])
        except OSError as exc:
            raise override.OverrideError(
                "The switch cannot be written: %s" % exc)
        return None

    @staticmethod
    def _level(view, name, text):
        try:
            return int(text)
        except ValueError:
            raise override.OverrideError("choose a level to hold")

    def _band(self, view, name, bound, text):
        """What a pin, minimum or cap at the chosen level comes to: a stored
        force on or off at the ends of the scale, or a held level between.
        Returns (state, level)."""
        if not view.levels.get(name):
            raise override.OverrideError("%r has no levels to choose from"
                                         % name)
        if text == "on":
            if bound == "at_most":
                raise override.OverrideError(
                    "A limit at always on changes nothing")
            return "on", None
        if text == "off":
            if bound == "at_least":
                raise override.OverrideError(
                    "A minimum of off changes nothing")
            return "off", None
        return "level", self._level(view, name, text)

    @staticmethod
    def _adds_load(view, name, state, level, bound):
        """Whether the override asked for can add load."""
        if state == "on":
            return True
        if state == "off":
            return False
        if bound == "at_most":
            return False
        tier = (view.published.get(name) or {}).get("shed_level")
        return guard_zone.expands(
            {"force": "level", "level": level, "bound": bound},
            None if tier is None else int(tier)) or (
                tier is None and bound == "exactly")


class Server(http.server.HTTPServer):
    """One request at a time, and an exit after a quiet spell."""

    def __init__(self, address, handler, listening=None):
        self.idle = False
        if listening is not None:
            super().__init__(address, handler, bind_and_activate=False)
            self.socket = listening
            self.server_address = listening.getsockname()
        else:
            super().__init__(address, handler)
        self.timeout = IDLE_SECONDS

    def handle_timeout(self):
        self.idle = True

    def verify_request(self, request, client_address):
        # Closed before a byte is read, so a client the page does not answer
        # cannot hold the one handler by sending slowly.
        return allowed_client(client_address[0])

    def serve_until_idle(self):
        while not self.idle:
            self.handle_request()


def handler_for(paths):
    return type("BoundHandler", (Handler,), {"paths": paths})


def inherited_socket():
    """The listening socket systemd passed, or None when started by hand."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    if int(os.environ.get("LISTEN_FDS") or 0) < 1:
        return None
    return socket.socket(fileno=3)

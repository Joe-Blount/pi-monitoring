"""Keep a node on the internet when its first uplink is up but dead.

A node can have two ways out: a cable to a router, and a wireless link to a
second one. The kernel prefers the cable while it has a link, even when the
router behind it has stopped passing traffic. This module tests each way out
on its own and moves the preference to the other one when the first is dead.

Nothing is ever taken away. The default route of the first uplink is kept and
only its metric is raised, so the second uplink wins while the first stays
known and can still be tested. When the first answers again, for several
checks in a row, its metric goes back. If both are dead nothing changes.

A demoted route is one whose metric is at least demote_by. Demoting adds
demote_by to the metric and promoting takes it off, so a restore always
returns to the metric the address lease gave.
"""

import json
import os
import subprocess

import yaml

CONFIG_PATH = "/etc/monitoring/uplink.yaml"
STATE_PATH = "/var/lib/uplink/state.json"

DEFAULTS = {
    "primary": "eth0",
    "backup": "wlan0",
    "probe_hosts": ["1.1.1.1", "8.8.8.8"],
    "fail_checks": 3,
    "recover_checks": 3,
    "demote_by": 1000,
    "probe_timeout": 3,
}


class UplinkError(ValueError):
    """The configuration cannot be used."""


def load_config(path=CONFIG_PATH):
    with open(path) as handle:
        raw = yaml.safe_load(handle) or {}
    if not isinstance(raw, dict):
        raise UplinkError("%s must hold a mapping" % path)
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise UplinkError("unknown keys: %s" % ", ".join(unknown))
    config = dict(DEFAULTS, **raw)
    for key in ("primary", "backup"):
        if not isinstance(config[key], str) or not config[key].isalnum():
            raise UplinkError("%s must be an interface name" % key)
    if config["primary"] == config["backup"]:
        raise UplinkError("primary and backup must differ")
    hosts = config["probe_hosts"]
    if (not isinstance(hosts, list) or not hosts
            or not all(isinstance(host, str) and host and
                       not host.startswith("-") for host in hosts)):
        raise UplinkError("probe_hosts must be a list of host names")
    for key in ("fail_checks", "recover_checks", "demote_by",
                "probe_timeout"):
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise UplinkError("%s must be a whole number above zero" % key)
    return config


def load_state(path=STATE_PATH):
    try:
        with open(path) as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {}
    return {key: state.get(key) if isinstance(state.get(key), int) else 0
            for key in ("failing", "recovering")}


def save_state(state, path=STATE_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w") as handle:
        json.dump(state, handle)
    os.replace(temporary, path)


def default_routes(run, interface):
    """The default routes through one interface, each as a dict with the
    gateway and the metric."""
    out = run(["ip", "-j", "-4", "route", "show", "default", "dev",
               interface])
    try:
        routes = json.loads(out or "[]")
    except ValueError:
        return []
    found = []
    for route in routes:
        if isinstance(route, dict) and route.get("gateway"):
            found.append({"gateway": route["gateway"],
                          "metric": int(route.get("metric", 0))})
    return found


def probe(run, interface, hosts, timeout):
    """Whether any host answers through this one interface."""
    for host in hosts:
        if run(["ping", "-I", interface, "-c", "1", "-W", str(timeout),
                host], check=True):
            return True
    return False


def decide(state, config, demoted, primary_ok, backup_ok):
    """What this check does, and the counters for the next one.

    Returns (action, state) with action one of "none", "demote", "promote".
    The first uplink is demoted after fail_checks dead checks in a row, only
    when the second one is alive. It is promoted after recover_checks live
    checks in a row.
    """
    failing, recovering = state["failing"], state["recovering"]
    action = "none"
    if demoted:
        failing = 0
        recovering = recovering + 1 if primary_ok else 0
        if recovering >= config["recover_checks"]:
            action, recovering = "promote", 0
    else:
        recovering = 0
        failing = failing + 1 if not primary_ok else 0
        if failing >= config["fail_checks"] and backup_ok:
            action, failing = "demote", 0
    return action, {"failing": failing, "recovering": recovering}


def check(config, run, state_path=STATE_PATH, dry_run=False, say=print):
    """One check. Returns the action taken."""
    primary, backup = config["primary"], config["backup"]
    routes = default_routes(run, primary)
    demoted = bool(routes) and all(
        route["metric"] >= config["demote_by"] for route in routes)
    primary_ok = bool(routes) and probe(
        run, primary, config["probe_hosts"], config["probe_timeout"])
    backup_ok = probe(run, backup, config["probe_hosts"],
                      config["probe_timeout"])
    state = load_state(state_path)
    action, state = decide(state, config, demoted, primary_ok, backup_ok)
    say("%s %s, %s %s, %s: %s" % (
        primary, "up" if primary_ok else "dead", backup,
        "up" if backup_ok else "dead",
        "demoted" if demoted else "preferred", action))
    if action != "none" and not dry_run:
        by = config["demote_by"]
        set_metric(run, routes, by if action == "demote" else -by, primary)
    if not dry_run:
        save_state(state, state_path)
    return action


def set_metric(run, routes, change, interface):
    """Change the metric of each default route of the interface by `change`.
    The new route is added before the old one is removed, so the interface
    never has none."""
    for route in routes:
        target = max(0, route["metric"] + change)
        if target == route["metric"]:
            continue
        run(["ip", "route", "add", "default", "via", route["gateway"],
             "dev", interface, "metric", str(target)])
        run(["ip", "route", "del", "default", "via", route["gateway"],
             "dev", interface, "metric", str(route["metric"])])


def run_command(args, check=False):
    """Run a command. Returns its output, or with check, whether it passed."""
    try:
        done = subprocess.run(args, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False if check else ""
    if check:
        return done.returncode == 0
    return done.stdout

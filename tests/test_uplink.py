"""The uplink check: which way out a node prefers."""

import json

import pytest

from monitoring import uplink

CONFIG = dict(uplink.DEFAULTS)


class Net:
    """A fake network: which interfaces answer, and the default routes."""

    def __init__(self, routes, alive):
        self.routes = routes
        self.alive = set(alive)
        self.calls = []

    def __call__(self, args, check=False):
        self.calls.append(list(args))
        if args[:2] == ["ip", "-j"]:
            interface = args[-1]
            return json.dumps([
                {"dst": "default", "gateway": gateway, "dev": interface,
                 "metric": metric}
                for gateway, metric in self.routes.get(interface, [])])
        if args[0] == "ping":
            return args[2] in self.alive
        return ""

    def changes(self):
        return [call for call in self.calls if call[:3] == ["ip", "route",
                                                              "add"]
                or call[:3] == ["ip", "route", "del"]]


def state(failing=0, recovering=0):
    return {"failing": failing, "recovering": recovering}


def test_config_defaults_load_from_an_empty_file(tmp_path):
    path = tmp_path / "uplink.yaml"
    path.write_text("")
    assert uplink.load_config(str(path)) == CONFIG


@pytest.mark.parametrize("text", [
    "primary: eth0\nbackup: eth0\n",
    "probe_hosts: []\n",
    "probe_hosts: ['-c']\n",
    "fail_checks: 0\n",
    "fail_checks: true\n",
    "demote_by: 1.5\n",
    "colour: red\n",
    "- a\n- b\n",
    "primary: 'eth 0'\n"])
def test_a_bad_config_is_refused(tmp_path, text):
    path = tmp_path / "uplink.yaml"
    path.write_text(text)
    with pytest.raises(uplink.UplinkError):
        uplink.load_config(str(path))


def test_the_first_uplink_is_demoted_after_enough_dead_checks():
    s = state()
    for _ in range(CONFIG["fail_checks"] - 1):
        action, s = uplink.decide(s, CONFIG, False, False, True)
        assert action == "none"
    action, s = uplink.decide(s, CONFIG, False, False, True)
    assert action == "demote"
    assert s == state()


def test_a_live_check_restarts_the_count_of_dead_ones():
    s = state()
    for _ in range(CONFIG["fail_checks"] - 1):
        _, s = uplink.decide(s, CONFIG, False, False, True)
    _, s = uplink.decide(s, CONFIG, False, True, True)
    assert s == state()


def test_nothing_changes_while_both_uplinks_are_dead():
    s = state()
    for _ in range(CONFIG["fail_checks"] * 3):
        action, s = uplink.decide(s, CONFIG, False, False, False)
        assert action == "none"


def test_the_first_uplink_is_promoted_after_enough_live_checks():
    s = state()
    for _ in range(CONFIG["recover_checks"] - 1):
        action, s = uplink.decide(s, CONFIG, True, True, True)
        assert action == "none"
    action, s = uplink.decide(s, CONFIG, True, True, True)
    assert action == "promote"


def test_a_dead_check_restarts_the_count_of_live_ones():
    s = state()
    for _ in range(CONFIG["recover_checks"] - 1):
        _, s = uplink.decide(s, CONFIG, True, True, True)
    _, s = uplink.decide(s, CONFIG, True, False, True)
    assert s == state()


def test_a_check_demotes_by_adding_to_the_metric(tmp_path):
    net = Net({"eth0": [("192.168.50.1", 202)], "wlan0": [("10.0.0.1", 303)]},
              alive=set())
    config = dict(CONFIG, fail_checks=1)
    path = str(tmp_path / "state.json")

    def run(args, check=False):
        if args[0] == "ping":
            return args[2] == "wlan0"
        return net(args, check)
    action = uplink.check(config, run, state_path=path, say=lambda text: None)
    assert action == "demote"
    assert net.changes() == [
        ["ip", "route", "add", "default", "via", "192.168.50.1", "dev",
         "eth0", "metric", "1202"],
        ["ip", "route", "del", "default", "via", "192.168.50.1", "dev",
         "eth0", "metric", "202"]]


def test_a_check_promotes_by_taking_the_amount_off(tmp_path):
    net = Net({"eth0": [("192.168.50.1", 1202)], "wlan0": [("10.0.0.1", 303)]},
              alive=set())
    config = dict(CONFIG, recover_checks=1)
    path = str(tmp_path / "state.json")

    def run(args, check=False):
        if args[0] == "ping":
            return True
        return net(args, check)
    action = uplink.check(config, run, state_path=path, say=lambda text: None)
    assert action == "promote"
    assert net.changes() == [
        ["ip", "route", "add", "default", "via", "192.168.50.1", "dev",
         "eth0", "metric", "202"],
        ["ip", "route", "del", "default", "via", "192.168.50.1", "dev",
         "eth0", "metric", "1202"]]


def test_a_dry_run_changes_no_route_and_saves_nothing(tmp_path):
    net = Net({"eth0": [("192.168.50.1", 202)], "wlan0": [("10.0.0.1", 303)]},
              alive=set())
    config = dict(CONFIG, fail_checks=1)
    path = tmp_path / "state.json"

    def run(args, check=False):
        if args[0] == "ping":
            return args[2] == "wlan0"
        return net(args, check)
    uplink.check(config, run, state_path=str(path), dry_run=True,
                 say=lambda text: None)
    assert net.changes() == []
    assert not path.exists()


def test_an_interface_with_no_default_route_is_not_alive(tmp_path):
    net = Net({"wlan0": [("10.0.0.1", 303)]}, alive=set())
    pings = []

    def run(args, check=False):
        if args[0] == "ping":
            pings.append(args[3])
            return True
        return net(args, check)
    uplink.check(CONFIG, run, state_path=str(tmp_path / "s.json"),
                 say=lambda text: None)
    assert "eth0" not in pings


def test_a_probe_goes_out_through_the_named_interface():
    seen = []

    def run(args, check=False):
        seen.append(args)
        return False
    assert uplink.probe(run, "wlan0", ["a", "b"], 3) is False
    assert [call[:4] for call in seen] == [["ping", "-I", "wlan0", "-c"]] * 2


def test_state_survives_a_round_trip_and_a_bad_file(tmp_path):
    path = str(tmp_path / "state.json")
    uplink.save_state({"failing": 2, "recovering": 1}, path)
    assert uplink.load_state(path) == {"failing": 2, "recovering": 1}
    (tmp_path / "state.json").write_text("not json")
    assert uplink.load_state(path) == {"failing": 0, "recovering": 0}

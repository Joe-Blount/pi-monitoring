"""The override page, served for real on a loopback port."""

import http.client
import json
import os
import re
import threading
import time
import urllib.parse

import pytest

from monitoring.control import files, page
from tests.test_control_cli import BOOT, LADDER, controlled_node, location_file


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    paths = page.Paths(str(controlled_node(tmp_path)),
                       switches=str(tmp_path / "switches.json"),
                       published=str(tmp_path / "control.json"),
                       readings=str(tmp_path / "readings"), boot=BOOT)
    server = page.Server(("127.0.0.1", 0), page.handler_for(paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, paths
    server.shutdown()
    server.server_close()


def request(server, method, path, form=None, origin=True, host_header=None):
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(host, port, timeout=5)
    headers = {}
    if host_header:
        headers["Host"] = host_header
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if origin is True:
        headers["Origin"] = "http://%s:%d" % (host, port)
    elif origin:
        headers["Origin"] = origin
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    text = response.read().decode()
    connection.close()
    return response.status, text


def publish(paths, powered=1.0, reason="all tiers clear", **fields):
    entry = {"powered": powered, "reason": reason}
    entry.update(fields)
    files.write_json(paths.published, {
        "fields": {"passes": 1.0}, "boot_id": BOOT,
        "monotonic": files.monotonic(),
        "loads": {"cameras": entry}})


def switches(paths):
    with open(paths.switches) as handle:
        return json.load(handle)


def test_the_page_shows_each_load_with_its_published_state(served):
    server, paths = served
    publish(paths, reason="soc=50.0 above every threshold", shed_level=1.0,
            reason_code=1.0)
    status, text = request(server, "GET", "/")
    assert status == 200
    assert "cameras" in text
    assert "Day only (on 05:00 to 22:00, off at night)" in text
    assert "Below 50%: day only. Below 10%: off." in text
    assert "above every threshold" not in text
    assert "has not published in the last" not in text


def test_a_forced_load_shows_the_mode_it_goes_back_to(served):
    server, paths = served
    publish(paths, shed_level=0.0, reason_code=4.0)
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "off", "for": "1h"})
    assert status in (200, 303)
    _, text = request(server, "GET", "/")
    assert "Forced <b>off</b> until" in text
    assert "Then: always on. Battery" in text


def test_a_load_turned_off_in_the_node_file_is_listed_without_buttons(
        tmp_path, monkeypatch):
    node = controlled_node(tmp_path)
    node.write_text(node.read_text() + "    spare:\n      type: dc_branch\n"
                    "      enabled: false\n")
    view = page.View(page.Paths(str(node),
                                switches=str(tmp_path / "switches.json"),
                                published=str(tmp_path / "control.json"),
                                readings=str(tmp_path / "readings"),
                                boot=BOOT))
    text = page.render(view)
    assert "<b>spare</b>" in text
    assert "Turned off in settings" in text
    assert "value='spare'" not in text


def test_the_page_warns_when_the_controller_has_published_nothing(served):
    server, _ = served
    status, text = request(server, "GET", "/")
    assert status == 200
    assert "has not published in the last" in text


def test_the_page_shows_the_reading_a_load_decides_on(served):
    server, paths = served
    files.publish_reading({"state_of_charge_pct": 42.0, "pv_volts": 18.5},
                          "bms", directory=paths.readings, boot=BOOT)
    _, text = request(server, "GET", "/")
    assert "state_of_charge_pct: <b>42</b>" in text
    assert "pv_volts: <b>18.5</b>" in text


def test_a_force_from_the_page_is_written_with_its_expiry(served):
    server, paths = served
    before = time.time()
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "on", "for": "5m"})
    assert status == 303
    entry = switches(paths)["loads"]["cameras"]
    assert entry["force"] == "on"
    assert before + 290 < entry["expires_epoch"] < time.time() + 310
    _, text = request(server, "GET", "/")
    assert "Forced <b>on</b>" in text


def test_a_force_until_a_local_time_is_written(served):
    server, paths = served
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "off", "for": "until",
                         "until": "2099-01-01T12:00"})
    assert status == 303
    assert switches(paths)["loads"]["cameras"]["force"] == "off"


def test_a_force_until_a_time_already_past_is_refused(served):
    server, paths = served
    status, text = request(server, "POST", "/force",
                           {"load": "cameras", "state": "on", "for": "until",
                            "until": "2000-01-01T12:00"})
    assert status == 400 and "already passed" in text


def test_clear_from_the_page_removes_the_force(served):
    server, paths = served
    request(server, "POST", "/force",
            {"load": "cameras", "state": "on", "for": "1h"})
    status, _ = request(server, "POST", "/clear", {"load": "cameras"})
    assert status == 303
    assert switches(paths)["loads"] == {}


def test_shedding_from_the_page_sets_the_switch(served):
    server, paths = served
    status, _ = request(server, "POST", "/shedding", {"state": "off"})
    assert status == 303
    assert switches(paths)["shedding_enabled"] is False


def test_a_post_from_another_site_is_refused(served):
    server, paths = served
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "on", "for": "1h"},
                        origin="http://elsewhere.example")
    assert status == 403
    assert files.read_switches(paths.switches)["loads"] == {}


def test_a_post_with_no_origin_is_refused(served):
    server, paths = served
    status, _ = request(server, "POST", "/shedding", {"state": "off"},
                        origin=None)
    assert status == 403


def test_a_force_on_an_unknown_load_is_refused(served):
    server, paths = served
    status, _ = request(server, "POST", "/force",
                        {"load": "pump", "state": "on", "for": "1h"})
    assert status == 400
    assert files.read_switches(paths.switches)["loads"] == {}


def test_a_duration_the_page_does_not_offer_is_refused(served):
    server, paths = served
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "on", "for": "30d"})
    assert status == 400


def test_a_change_from_the_page_is_logged_with_the_client_and_the_action(
        served, capfd):
    server, _ = served
    request(server, "GET", "/")
    assert request(server, "POST", "/force",
                   {"load": "cameras", "state": "on", "for": "5m"})[0] == 303
    assert request(server, "POST", "/shedding", {"state": "off"})[0] == 303
    assert request(server, "POST", "/force",
                   {"load": "nowhere", "state": "on", "for": "5m"})[0] == 400
    lines = capfd.readouterr().err.splitlines()
    assert lines == [
        "control-page: 127.0.0.1 /force load=cameras state=on for=5m",
        "control-page: 127.0.0.1 /shedding state=off"]


@pytest.fixture
def untrusted(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITORING_TIME_SYNCED_MARKER",
                       str(tmp_path / "never-synced"))
    monkeypatch.setenv("MONITORING_RTC", str(tmp_path / "no-clock-hardware"))


@pytest.mark.parametrize("action, form", [
    ("/force", {"state": "on", "for": "1h"}),
    ("/band", {"mode": "at_most", "level": "1", "for": "1h"}),
    ("/hold", {"level": "1", "for": "1h"})])
def test_an_override_with_an_end_time_is_refused_on_an_untrusted_clock(
        served, untrusted, action, form):
    server, paths = served
    status, text = request(server, "POST", action,
                           dict(form, load="cameras"))
    assert status == 400
    assert "clock on this machine is not trusted" in text
    assert not os.path.exists(paths.switches)


@pytest.mark.parametrize("action, form", [
    ("/force", {"state": "off", "for": "1h"}),
    ("/band", {"mode": "exactly", "level": "off", "for": "1h"})])
def test_a_force_off_is_taken_on_an_untrusted_clock(served, untrusted,
                                                    action, form):
    server, paths = served
    status, _ = request(server, "POST", action, dict(form, load="cameras"))
    assert status == 303
    assert switches(paths)["loads"]["cameras"]["force"] == "off"


def test_the_shedding_switch_is_taken_on_an_untrusted_clock(served,
                                                           untrusted):
    server, paths = served
    assert request(server, "POST", "/shedding", {"state": "off"})[0] == 303
    assert switches(paths)["shedding_enabled"] is False


@pytest.mark.parametrize("address,allowed", [
    ("127.0.0.1", True), ("192.168.50.20", True), ("100.64.0.1", True),
    ("fd7a:115c:a1e0::1", True), ("::ffff:192.168.1.5", True),
    ("8.8.8.8", False), ("2001:4860:4860::8888", False),
    ("2001:0:4136:e378::1", False), ("junk", False)])
def test_only_the_tailnet_and_the_site_network_may_use_the_page(
        address, allowed):
    assert page.allowed_client(address) is allowed


def test_the_server_exits_after_a_quiet_spell(tmp_path, monkeypatch):
    monkeypatch.setattr(page, "IDLE_SECONDS", 0.2)
    paths = page.Paths(str(tmp_path / "node.yaml"))
    server = page.Server(("127.0.0.1", 0), page.handler_for(paths))
    thread = threading.Thread(target=server.serve_until_idle, daemon=True)
    thread.start()
    thread.join(timeout=5)
    server.server_close()
    assert not thread.is_alive()


def test_a_request_naming_a_foreign_host_is_refused(served):
    """A name that resolves to this machine but belongs to another site."""
    server, paths = served
    origin = "http://evil.example:%d" % server.server_address[1]
    status, _ = request(server, "POST", "/shedding", {"state": "off"},
                        origin=origin, host_header=origin[7:])
    assert status == 403
    assert files.read_switches(paths.switches)["shedding_enabled"] is True


@pytest.mark.parametrize("host,allowed", [
    ("100.64.0.1:8088", True), ("[fd7a:115c:a1e0::1]:8088", True),
    ("blind1pi.tail1234.ts.net:8088", True), ("evil.example:8088", False),
    ("8.8.8.8:8088", False), ("", False)])
def test_only_this_machines_own_names_are_answered(host, allowed):
    assert page.allowed_host(host) is allowed


def test_a_force_past_its_expiry_can_still_be_cleared(served):
    server, paths = served
    files.write_switches({"loads": {"cameras": {
        "force": "off", "expires_epoch": 1.0}}}, paths.switches)
    _, text = request(server, "GET", "/")
    assert "Forced <b>off</b> expired" in text
    assert "action=/clear" in text


def test_a_silent_connection_does_not_hold_the_page(served, monkeypatch):
    import socket
    server, _ = served
    monkeypatch.setattr(page.Handler, "timeout", 0.3)
    idle = socket.create_connection(server.server_address[:2])
    try:
        status, _ = request(server, "GET", "/")
        assert status == 200
    finally:
        idle.close()


# -- an irrigation load -----------------------------------------------------

IRRIGATION_NODE = """\
site: test
node: test
measurement: test
devices:
  - {name: bms, driver: jbd, mode: poll, params: {address: "AA:BB:CC:DD:EE:FF"}}
  - {name: shunt, driver: qinglan, mode: poll, params: {address: "AA:BB:CC:DD:EE:00"}}
  - {name: mppt, driver: vedirect, mode: resident, params: {port: /dev/null}}
control:
  enabled: true
  relay_trigger: low
  loads:
    irrigation:
%s
"""


@pytest.fixture
def irrigated(tmp_path, monkeypatch):
    import yaml
    from tests.test_irrigation import BLOCK
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    block = yaml.safe_dump(BLOCK, default_flow_style=False)
    node = tmp_path / "node.yaml"
    node.write_text(IRRIGATION_NODE % "\n".join(
        "      " + line for line in block.splitlines()))
    paths = page.Paths(str(node), switches=str(tmp_path / "switches.json"),
                       published=str(tmp_path / "control.json"),
                       readings=str(tmp_path / "readings"), boot=BOOT)
    server = page.Server(("127.0.0.1", 0), page.handler_for(paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, paths
    server.shutdown()
    server.server_close()


def test_an_irrigation_load_shows_a_run_row_and_an_inverter_row(irrigated):
    server, _ = irrigated
    status, text = request(server, "GET", "/")
    assert status == 200
    assert "<b>irrigation</b>" in text and "<b>irrigation.inverter</b>" in text
    assert ">Run</button>" in text and ">Keep off</button>" in text


def test_a_run_takes_only_the_run_lengths(irrigated):
    server, paths = irrigated
    status, _ = request(server, "POST", "/force",
                        {"load": "irrigation", "state": "on", "for": "4h"})
    assert status == 400
    status, _ = request(server, "POST", "/force",
                        {"load": "irrigation", "state": "on", "for": "30m"})
    assert status == 303
    status, _ = request(server, "POST", "/force",
                        {"load": "irrigation.inverter", "state": "on",
                         "for": "4h"})
    assert status == 303
    assert set(switches(paths)["loads"]) == {"irrigation",
                                             "irrigation.inverter"}


def test_the_lockout_can_be_cleared_from_the_page(irrigated):
    server, paths = irrigated
    status, _ = request(server, "POST", "/clear-lockout",
                        {"load": "irrigation"})
    assert status == 303
    assert "at" in switches(paths)["loads"]["irrigation.clear_lockout"]
    status, _ = request(server, "POST", "/clear-lockout",
                        {"load": "irrigation.inverter"})
    assert status == 400


def test_a_client_the_page_does_not_answer_is_closed_before_it_is_read():
    server = page.Server(("127.0.0.1", 0), page.Handler)
    try:
        assert not server.verify_request(None, ("8.8.8.8", 5000))
        assert server.verify_request(None, ("100.70.1.2", 5000))
    finally:
        server.server_close()


# -- holding a load at a level ----------------------------------------------

DAY_ONLY = "Day only (on 05:00 to 22:00, off at night)"


def test_the_page_offers_each_level_by_its_words_and_never_by_number(served):
    server, _ = served
    _, text = request(server, "GET", "/")
    assert "<option value=1>%s</option>" % DAY_ONLY in text
    assert "<option value=on>Always on</option>" in text
    assert "<option value=off>Off</option>" in text
    assert "Pin to" in text and "Keep at least" in text and "Limit to" in text
    assert "Off to save battery</option>" not in text


def test_a_level_held_from_the_page_is_written_with_its_expiry(served):
    server, paths = served
    before = time.time()
    status, _ = request(server, "POST", "/hold",
                        {"load": "cameras", "level": "2", "for": "1h"})
    assert status == 303
    entry = switches(paths)["loads"]["cameras"]
    assert entry["force"] == "level" and entry["level"] == 2
    assert before + 3590 < entry["expires_epoch"] < time.time() + 3610


def test_a_held_level_is_shown_in_words_and_can_be_cleared(served):
    server, paths = served
    request(server, "POST", "/hold",
            {"load": "cameras", "level": "2", "for": "1h"})
    _, text = request(server, "GET", "/")
    assert "Pinned to <b>Off to save battery</b>" in text
    status, _ = request(server, "POST", "/clear", {"load": "cameras"})
    assert status == 303
    assert switches(paths)["loads"] == {}


def test_a_level_until_a_local_time_is_written(served):
    server, paths = served
    status, _ = request(server, "POST", "/hold",
                        {"load": "cameras", "level": "1", "for": "until",
                         "until": "2099-01-01T12:00"})
    # Saved, and cut to the longest a level held exactly may last.
    assert status == 200
    assert switches(paths)["loads"]["cameras"]["level"] == 1


@pytest.mark.parametrize("level", ["0", "3", "-1", "two", ""])
def test_a_level_the_ladder_does_not_have_is_refused(served, level):
    server, paths = served
    status, _ = request(server, "POST", "/hold",
                        {"load": "cameras", "level": level, "for": "1h"})
    assert status == 400
    assert not os.path.exists(paths.switches)


def test_a_level_cannot_be_held_for_a_load_that_is_not_here(served):
    server, _ = served
    status, _ = request(server, "POST", "/hold",
                        {"load": "nowhere", "level": "1", "for": "1h"})
    assert status == 400


def test_a_hold_for_a_duration_the_page_does_not_offer_is_refused(served):
    server, _ = served
    status, _ = request(server, "POST", "/hold",
                        {"load": "cameras", "level": "1", "for": "99h"})
    assert status == 400


def test_a_hold_from_another_site_is_refused(served):
    server, _ = served
    status, _ = request(server, "POST", "/hold",
                        {"load": "cameras", "level": "1", "for": "1h"},
                        origin="http://evil.example")
    assert status == 403


def test_a_load_with_no_ladder_offers_no_levels(irrigated):
    server, _ = irrigated
    _, text = request(server, "GET", "/")
    assert "action=/band" not in text


def test_a_held_load_shows_what_it_goes_back_to_beside_the_hold(served):
    server, paths = served
    publish(paths)
    request(server, "POST", "/hold",
            {"load": "cameras", "level": "2", "for": "1h"})
    _, text = request(server, "GET", "/")
    assert "Pinned to <b>Off to save battery</b>" in text
    assert "Then: " in text


# -- a pin, a minimum or a cap ------------------------------------------------

def band(server, **form):
    base = {"load": "cameras", "mode": "exactly", "level": "1", "for": "1h"}
    base.update(form)
    return request(server, "POST", "/band", base)


@pytest.mark.parametrize("mode", ["exactly", "at_least", "at_most"])
def test_a_level_is_held_with_the_way_it_binds(served, mode):
    server, paths = served
    status, _ = band(server, mode=mode)
    assert status == 303
    entry = switches(paths)["loads"]["cameras"]
    assert (entry["force"], entry["level"], entry["bound"]) == (
        "level", 1, mode)


def test_always_on_and_off_at_the_ends_of_the_scale_are_forces(served):
    server, paths = served
    assert band(server, level="on", mode="at_least")[0] == 303
    assert switches(paths)["loads"]["cameras"]["force"] == "on"
    assert band(server, level="off", mode="at_most")[0] == 303
    assert switches(paths)["loads"]["cameras"]["force"] == "off"
    assert band(server, level="on", mode="exactly")[0] == 303
    assert switches(paths)["loads"]["cameras"]["force"] == "on"


@pytest.mark.parametrize("level, mode", [("on", "at_most"),
                                         ("off", "at_least")])
def test_a_bound_that_changes_nothing_is_refused(served, level, mode):
    server, paths = served
    status, text = band(server, level=level, mode=mode)
    assert status == 400 and "changes nothing" in text
    assert not os.path.exists(paths.switches)


@pytest.mark.parametrize("form", [{"mode": "about"}, {"level": "x"},
                                  {"for": "9d"}, {"load": "nowhere"}])
def test_a_band_with_a_wrong_field_is_refused(served, form):
    server, paths = served
    assert band(server, **form)[0] == 400
    assert not os.path.exists(paths.switches)


def test_the_page_says_how_each_override_binds(served):
    server, _ = served
    for mode, words in (("exactly", "Pinned to"), ("at_least",
                        "Kept at least at"), ("at_most", "Limited to")):
        band(server, mode=mode)
        _, text = request(server, "GET", "/")
        assert "%s <b>%s</b>" % (words, DAY_ONLY) in text


def test_clearing_all_overrides_leaves_a_lockout_request(served):
    server, paths = served
    band(server)
    files.write_json(paths.switches, {"shedding_enabled": True, "loads": dict(
        switches(paths)["loads"], **{"x.clear_lockout": {"at": 1.0}})})
    status, _ = request(server, "POST", "/clear-all", {})
    assert status == 303
    assert list(switches(paths)["loads"]) == ["x.clear_lockout"]


# -- the low-battery guard on the page ---------------------------------------

GUARDED = ("  guard:\n    sources:\n      pack_soc: "
           "{device: bms, field: state_of_charge_pct}\n"
           "    max_duration: 2h\n")


def serve_node(tmp_path, monkeypatch, extra_control):
    """A page served for a node with `extra_control` in its control block.
    Yields the server and its paths, and stops the server."""
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    paths = page.Paths(
        str(controlled_node(tmp_path, extra_control=extra_control)),
        switches=str(tmp_path / "switches.json"),
        published=str(tmp_path / "control.json"),
        readings=str(tmp_path / "readings"), boot=BOOT)
    server = page.Server(("127.0.0.1", 0), page.handler_for(paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, paths
    server.shutdown()
    server.server_close()


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    yield from serve_node(tmp_path, monkeypatch, GUARDED)


#: The page offers "until the bank reads full" on a node with a resync
#: block, and reads nothing else from it.
RESYNC = "  resync: {}\n"


@pytest.fixture
def full_guarded(tmp_path, monkeypatch):
    yield from serve_node(tmp_path, monkeypatch, GUARDED + RESYNC)


@pytest.fixture
def full_unguarded(tmp_path, monkeypatch):
    yield from serve_node(tmp_path, monkeypatch, RESYNC)


def publish_guard(paths, zone, **fields):
    fields = dict({"passes": 1.0, "guard_zone": float(zone)}, **fields)
    files.write_json(paths.published, {
        "fields": fields, "boot_id": BOOT, "monotonic": files.monotonic(),
        "loads": {"cameras": {"powered": 1.0, "shed_level": 2.0,
                              "reason": "x"}}})


def test_an_open_battery_allows_a_minimum(guarded):
    server, paths = guarded
    publish_guard(paths, 0)
    assert band(server, mode="at_least")[0] == 303
    assert "brief" not in switches(paths)["loads"]["cameras"]


def test_a_closed_battery_refuses_a_minimum_and_a_force_on(guarded):
    server, paths = guarded
    publish_guard(paths, 2, guard_charge_pct=8.0)
    for form in ({"mode": "at_least"}, {"level": "on"}):
        status, text = band(server, **form)
        assert status == 400 and "battery is low" in text
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "on", "for": "5m"})
    assert status == 400
    assert not os.path.exists(paths.switches)


def test_a_closed_battery_still_takes_a_limit_and_a_force_off(guarded):
    server, paths = guarded
    publish_guard(paths, 2)
    assert band(server, mode="at_most")[0] == 303
    assert band(server, level="off")[0] == 303


def test_a_closed_battery_refuses_a_level_shallower_than_the_battery_gives(
        guarded):
    server, paths = guarded
    publish_guard(paths, 2)
    # The battery has the load at level 2, so level 1 would add load.
    assert band(server, mode="exactly", level="1")[0] == 400
    assert request(server, "POST", "/hold",
                   {"load": "cameras", "level": "1", "for": "1h"})[0] == 400
    assert band(server, mode="exactly", level="2")[0] == 303


def test_a_limited_battery_gives_one_brief_override_of_the_set_length(guarded):
    server, paths = guarded
    publish_guard(paths, 1, guard_brief_wait_seconds=0.0)
    before = time.time()
    status, text = band(server, mode="at_least", **{"for": "4h"})
    assert status == 200
    assert "lasts at most 5 minutes" in text and "You asked for 4 hours" in text
    entry = switches(paths)["loads"]["cameras"]
    assert entry["brief"] is True
    assert before + 290 < entry["expires_epoch"] < time.time() + 310


def test_a_limited_battery_refuses_a_second_brief_override_in_the_cooldown(
        guarded):
    server, paths = guarded
    publish_guard(paths, 1, guard_brief_wait_seconds=1800.0)
    status, text = band(server, mode="at_least")
    assert status == 400 and "30 min" in text


def test_a_node_with_a_guard_and_no_publication_counts_as_closed(guarded):
    server, paths = guarded
    status, _ = band(server, mode="at_least")
    assert status == 400


def test_an_override_that_adds_load_is_cut_to_the_guards_maximum_and_says_so(
        guarded):
    server, paths = guarded
    publish_guard(paths, 0)
    before = time.time()
    status, text = band(server, mode="at_least", **{"for": "4h"})
    assert status == 200
    assert ("An override that can add load can last at most 2 hours. You "
            "asked for 4 hours, so it was shortened to 2 hours.") in text
    expires = switches(paths)["loads"]["cameras"]["expires_epoch"]
    assert before + 7190 < expires < time.time() + 7210


def test_an_override_within_the_maximum_is_saved_with_no_notice(guarded):
    server, paths = guarded
    publish_guard(paths, 0)
    assert band(server, mode="at_least", **{"for": "1h"})[0] == 303


def test_an_override_that_only_reduces_load_may_last_a_week(guarded):
    server, paths = guarded
    publish_guard(paths, 0)
    before = time.time()
    assert band(server, mode="at_most", **{"for": "7d"})[0] == 303
    expires = switches(paths)["loads"]["cameras"]["expires_epoch"]
    assert before + 7 * 86400 - 10 < expires < time.time() + 7 * 86400 + 10


def test_an_override_that_only_reduces_load_is_cut_to_a_week_and_says_so(
        guarded):
    server, paths = guarded
    publish_guard(paths, 0)
    far = time.strftime("%Y-%m-%dT%H:%M",
                        time.localtime(time.time() + 30 * 86400))
    status, text = band(server, mode="at_most",
                        **{"for": "until", "until": far})
    assert status == 200
    # The time is read in the site's zone, which can differ from this
    # machine's by hours, so the length asked for is about thirty days.
    assert re.search(
        r"An override that only reduces load can last at most 7 days\. "
        r"You asked for (29 days \d+ hours?|30 days( \d+ hours?)?), so it "
        r"was shortened to 7 days\.", text)


def test_a_limit_until_the_bank_reads_full_lasts_as_long_as_a_limit_may(
        full_guarded):
    server, paths = full_guarded
    publish_guard(paths, 0)
    before = time.time()
    assert band(server, mode="at_most", **{"for": "full"})[0] == 303
    entry = switches(paths)["loads"]["cameras"]
    assert entry["until_full"] is True
    assert (before + 7 * 86400 - 10 < entry["expires_epoch"]
            < time.time() + 7 * 86400 + 10)


def test_a_minimum_until_the_bank_reads_full_lasts_as_long_as_one_that_adds_load(
        full_guarded):
    server, paths = full_guarded
    publish_guard(paths, 0)
    before = time.time()
    assert band(server, mode="at_least", **{"for": "full"})[0] == 303
    entry = switches(paths)["loads"]["cameras"]
    assert entry["until_full"] is True
    assert before + 7190 < entry["expires_epoch"] < time.time() + 7210


def test_a_limit_until_the_bank_reads_full_lasts_a_week_with_no_guard(
        full_unguarded):
    server, paths = full_unguarded
    before = time.time()
    assert band(server, mode="at_most", **{"for": "full"})[0] == 303
    entry = switches(paths)["loads"]["cameras"]
    assert (before + 7 * 86400 - 10 < entry["expires_epoch"]
            < time.time() + 7 * 86400 + 10)


def test_a_force_on_lasts_at_most_twelve_hours_on_a_node_with_no_guard(
        served):
    server, paths = served
    before = time.time()
    status, text = request(server, "POST", "/force",
                           {"load": "cameras", "state": "on", "for": "7d"})
    assert status == 200
    assert "shortened to 12 hours" in text
    expires = switches(paths)["loads"]["cameras"]["expires_epoch"]
    assert before + 12 * 3600 - 10 < expires < time.time() + 12 * 3600 + 10


def test_a_level_held_exactly_lasts_no_longer_than_an_override_that_adds_load(
        guarded):
    """It adds no load at the level the battery gives, and adds load once
    the battery sheds deeper."""
    server, paths = guarded
    publish_guard(paths, 0)
    before = time.time()
    status, text = band(server, mode="exactly", level="2", **{"for": "7d"})
    assert status == 200
    assert "shortened to 2 hours" in text
    expires = switches(paths)["loads"]["cameras"]["expires_epoch"]
    assert before + 7190 < expires < time.time() + 7210


def test_the_page_tells_what_the_guard_allows(guarded):
    server, paths = guarded
    publish_guard(paths, 1, guard_charge_pct=13.0,
                  guard_brief_wait_seconds=0.0)
    _, text = request(server, "GET", "/")
    assert "Battery is at 13%" in text and "one brief override of 5 min" in text
    publish_guard(paths, 2)
    _, text = request(server, "GET", "/")
    assert "no fresh charge reading" in text.lower()


def test_shedding_cannot_be_switched_off_while_the_battery_is_low(guarded):
    server, paths = guarded
    publish_guard(paths, 1)
    status, text = request(server, "POST", "/shedding", {"state": "off"})
    assert status == 400 and "shedding cannot be switched off" in text
    publish_guard(paths, 0)
    assert request(server, "POST", "/shedding", {"state": "off"})[0] == 303


def test_a_cap_is_not_counted_as_adding_load_when_the_level_is_unknown(
        guarded):
    server, paths = guarded
    files.write_json(paths.published, {
        "fields": {"passes": 1.0, "guard_zone": 2.0}, "boot_id": BOOT,
        "monotonic": files.monotonic(), "loads": {}})
    assert band(server, mode="at_most")[0] == 303
    assert "brief" not in switches(paths)["loads"]["cameras"]


def test_a_stale_publication_shows_no_charge(guarded):
    server, paths = guarded
    files.write_json(paths.published, {
        "fields": {"guard_zone": 1.0, "guard_charge_pct": 54.0},
        "boot_id": BOOT, "monotonic": files.monotonic() - 10000,
        "loads": {}})
    _, text = request(server, "GET", "/")
    assert "Battery is at 54%" not in text


def test_the_preview_baseline_is_every_hour_while_shedding_is_off(guarded):
    server, paths = guarded
    publish_guard(paths, 0)
    files.write_json(paths.switches, {"shedding_enabled": False, "loads": {}})
    _, text = request(server, "GET", "/")
    assert "data-tier='0'" in text
    publish_guard(paths, 1)
    _, text = request(server, "GET", "/")
    assert "data-tier='2'" in text


RECORDER = """\
    recorder:
      type: dc_branch
      control_pin: 10
      polarity: energize_to_shed
      auto_off:
        follows: [cameras]
""" + LADDER


@pytest.fixture
def following(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    paths = page.Paths(
        str(controlled_node(tmp_path, ladder=LADDER + RECORDER)),
        switches=str(tmp_path / "switches.json"),
        published=str(tmp_path / "control.json"),
        readings=str(tmp_path / "readings"), boot=BOOT)
    server = page.Server(("127.0.0.1", 0), page.handler_for(paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, paths
    server.shutdown()
    server.server_close()


def test_a_load_with_auto_off_has_a_box_and_the_others_have_none(following):
    server, _ = following
    _, text = request(server, "GET", "/")
    assert text.count("Auto off") == 1
    assert "name=state value=on onchange" in text
    assert "off for more than 2 hours" in text


def test_ticking_the_box_stores_the_setting_and_clearing_it_removes_it(following):
    server, paths = following
    assert request(server, "POST", "/auto-off",
                   {"load": "recorder", "state": "on"})[0] == 303
    assert switches(paths)["auto_off"] == {"recorder": True}
    _, text = request(server, "GET", "/")
    assert "value=on checked" in text
    assert request(server, "POST", "/auto-off", {"load": "recorder"})[0] == 303
    assert switches(paths)["auto_off"] == {}


def test_auto_off_is_refused_for_a_load_without_it(following):
    server, paths = following
    status, _ = request(server, "POST", "/auto-off",
                        {"load": "cameras", "state": "on"})
    assert status == 400
    assert files.read_switches(paths.switches)["auto_off"] == {}


# -- the push to top balance --------------------------------------------------

@pytest.fixture
def balancing(tmp_path, monkeypatch):
    from tests.test_control_cli import BALANCE_BLOCK
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    paths = page.Paths(
        str(controlled_node(tmp_path, extra_control=BALANCE_BLOCK)),
        switches=str(tmp_path / "switches.json"),
        published=str(tmp_path / "control.json"),
        readings=str(tmp_path / "readings"), boot=BOOT,
        balance=str(tmp_path / "top-balance.json"))
    server = page.Server(("127.0.0.1", 0), page.handler_for(paths))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, paths
    server.shutdown()
    server.server_close()


def test_a_node_without_a_balance_block_shows_no_push(served):
    server, _ = served
    _, text = request(server, "GET", "/")
    assert "Top balance" not in text
    assert "action=/balance" not in text


def test_the_page_offers_to_start_the_push(balancing):
    server, _ = balancing
    _, text = request(server, "GET", "/")
    assert "None recorded. A top balance is due." in text
    assert "Push to top balance is <b>off</b>" in text
    assert "<button name=state value=start>Start the push</button>" in text
    assert "It ends at top balance, or after 5 days." in text


def test_starting_the_push_from_the_page_stores_it(balancing):
    server, paths = balancing
    before = time.time()
    status, _ = request(server, "POST", "/balance", {"state": "start"})
    assert status == 303
    held = switches(paths)["balance_push"]
    assert before <= held["started_epoch"] <= time.time()
    assert held["expires_epoch"] == held["started_epoch"] + 5 * 86400
    _, text = request(server, "GET", "/")
    assert "<b>Push to top balance is on</b>" in text
    assert "<button name=state value=stop>Stop the push</button>" in text
    assert ("Held back by the push to top balance until it ends: limited "
            "to day only (on 05:00 to 22:00, off at night).") in text


def test_stopping_the_push_from_the_page_removes_it(balancing):
    server, paths = balancing
    request(server, "POST", "/balance", {"state": "start"})
    status, _ = request(server, "POST", "/balance", {"state": "stop"})
    assert status == 303
    assert "balance_push" not in switches(paths)


@pytest.mark.parametrize("origin", ["http://elsewhere.example", None])
def test_the_push_is_not_started_from_another_page(balancing, origin):
    server, paths = balancing
    status, _ = request(server, "POST", "/balance", {"state": "start"},
                        origin=origin)
    assert status == 403
    assert not os.path.exists(paths.switches)


def test_the_push_is_not_started_on_an_untrusted_clock(balancing, untrusted):
    server, paths = balancing
    status, text = request(server, "POST", "/balance", {"state": "start"})
    assert status == 400
    assert "clock on this machine is not trusted" in text
    assert not os.path.exists(paths.switches)


def test_the_push_is_stopped_on_an_untrusted_clock(balancing, untrusted):
    server, paths = balancing
    files.write_switches({"loads": {}, "balance_push": {
        "started_epoch": time.time(), "expires_epoch": time.time() + 60}},
        paths.switches)
    status, _ = request(server, "POST", "/balance", {"state": "stop"})
    assert status == 303
    assert "balance_push" not in switches(paths)


def test_the_push_is_refused_on_a_node_without_one(served):
    server, paths = served
    status, text = request(server, "POST", "/balance", {"state": "start"})
    assert status == 400
    assert "no push to top balance" in text
    assert not os.path.exists(paths.switches)


def test_the_page_shows_the_last_balance_and_the_cells(balancing):
    server, paths = balancing
    files.write_balance(time.time() - 20 * 86400, paths.balance)
    files.write_json(paths.published, {
        "fields": {"passes": 1.0, "balance_cell_max_volts": 3.512,
                   "balance_cell_spread_volts": 0.007,
                   "hold_remaining_s": 1800.0},
        "boot_id": BOOT, "monotonic": files.monotonic(),
        "loads": {"cameras": {"powered": 1.0, "reason": "all tiers clear"}}})
    _, text = request(server, "GET", "/")
    assert "20.0 days ago. A top balance is due." in text
    assert "Highest cell <b>3.512 V</b>, spread <b>7 mV</b>" in text
    assert "at least 3.50 V and under 10 mV, for 2 h 00 min" in text
    assert "Holding at the top: 30 min to go." in text


def test_a_node_with_no_load_to_control_shows_no_top_balance(tmp_path,
                                                             monkeypatch):
    """The loop tracks nothing there, so the page offers nothing."""
    from tests.test_control_cli import UNCONTROLLED
    monkeypatch.setenv("MONITORING_LOCATION", str(location_file(tmp_path)))
    node = tmp_path / "node.yaml"
    node.write_text(UNCONTROLLED)
    view = page.View(page.Paths(str(node),
                                switches=str(tmp_path / "switches.json"),
                                published=str(tmp_path / "control.json"),
                                readings=str(tmp_path / "readings"),
                                boot=BOOT,
                                balance=str(tmp_path / "top-balance.json")))
    assert view.balance is None and not view.problems
    text = page.render(view)
    assert "Top balance" not in text
    assert "action=/balance" not in text


def test_a_force_on_saved_during_a_push_says_the_push_holds_the_load(
        balancing):
    server, paths = balancing
    request(server, "POST", "/balance", {"state": "start"})
    status, text = request(server, "POST", "/force",
                           {"load": "cameras", "state": "on", "for": "1h"})
    assert status == 200
    cut = ("The push to top balance holds cameras to day only (on 05:00 to "
           "22:00, off at night) until it ends. This override runs it no "
           "more than that until then.")
    assert cut in text
    assert switches(paths)["loads"]["cameras"]["force"] == "on"
    _, text = request(server, "GET", "/")
    assert "<div class=notice>%s</div>" % cut in text


def test_a_short_force_on_saved_during_a_push_has_no_notice(balancing):
    server, paths = balancing
    request(server, "POST", "/balance", {"state": "start"})
    status, _ = request(server, "POST", "/force",
                        {"load": "cameras", "state": "on", "for": "5m"})
    assert status == 303
    assert switches(paths)["loads"]["cameras"]["short"] is True
    _, text = request(server, "GET", "/")
    assert "The push to top balance holds cameras" not in text


@pytest.mark.parametrize("form, stopped", [
    ({"state": "off", "for": "1h"}, False),
    ({"state": "on", "for": "1h"}, True)])
def test_an_override_the_push_does_not_cut_is_saved_without_a_notice(
        balancing, form, stopped):
    server, _ = balancing
    request(server, "POST", "/balance", {"state": "start"})
    if stopped:
        request(server, "POST", "/balance", {"state": "stop"})
    status, _ = request(server, "POST", "/force", dict(form, load="cameras"))
    assert status == 303
    _, text = request(server, "GET", "/")
    assert "The push to top balance holds cameras" not in text


def test_a_cap_saved_during_a_push_has_no_notice(balancing):
    server, _ = balancing
    request(server, "POST", "/balance", {"state": "start"})
    status, _ = request(server, "POST", "/band",
                        {"load": "cameras", "mode": "at_most", "level": "1",
                         "for": "1h"})
    assert status == 303


def test_start_offered_while_no_balance_is_due_says_so(balancing):
    server, paths = balancing
    files.write_balance(time.time() - 2 * 86400, paths.balance)
    _, text = request(server, "GET", "/")
    assert "Not due yet." in text
    assert "No top balance is due yet." in text
    files.write_balance(time.time() - 20 * 86400, paths.balance)
    _, text = request(server, "GET", "/")
    assert "No top balance is due yet." not in text


def test_the_page_says_when_a_completed_hold_still_stands(balancing):
    server, paths = balancing
    files.write_json(paths.published, {
        "fields": {"passes": 1.0, "balance_cell_max_volts": 3.512,
                   "balance_cell_spread_volts": 0.007,
                   "hold_remaining_s": 0.0, "balance_hold_done": 1.0},
        "boot_id": BOOT, "monotonic": files.monotonic(),
        "loads": {"cameras": {"powered": 1.0, "reason": "all tiers clear"}}})
    _, text = request(server, "GET", "/")
    assert "The cells held at the top for the whole hold" in text
    assert "Holding at the top" not in text

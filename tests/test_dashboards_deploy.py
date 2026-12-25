"""docs/dashboards/deploy.py puts the built dashboards into InfluxDB Cloud,
changes a dashboard only after Cloud's dry run shows the one expected
change, backs it up first, and never touches a dashboard kept in Cloud.

Every test but the transport's own runs against a fake Cloud. The
transport's tests use servers on the loopback address. None reaches the
network.
"""

import http.server
import importlib.util
import itertools
import json
import pathlib
import socket
import stat
import sys
import threading
import urllib.parse

import pytest

from tests import dashboards_deploy_fixtures as fx
from tests.test_dashboards import BUILT

REPO = pathlib.Path(__file__).resolve().parent.parent
DASHBOARDS = REPO / "docs" / "dashboards"
CLOUD_DIR = DASHBOARDS / "cloud"

_spec = importlib.util.spec_from_file_location(
    "dashboards_deploy", str(DASHBOARDS / "deploy.py"))
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

TOKEN = "tQ7zK2mP9xL4vB8nR3wY6cH1jF5dG0sA"
ORG = "org0001"
ENV = {"INFLUX_HOST": "https://cloud.example", "INFLUX_ORG": "home",
       "INFLUX_WRITE_TOKEN": TOKEN}


def _item(stem):
    (item,) = json.loads((DASHBOARDS / (stem + ".json")).read_text())
    return item


def _name(stem):
    return _item(stem)["spec"]["name"]


def _meta(stem):
    return _item(stem)["metadata"]["name"]


def _charts(stem):
    return len(_item(stem)["spec"]["charts"])


class FakeCloud:
    """Enough of the Cloud API for a deploy, kept in memory. A failed
    assertion inside it is kept as well as raised, so that no caller can
    hide it."""

    def __init__(self):
        self.dashboards = {}
        self.stacks = []
        self.calls = []
        self.errors = []
        self.sleeps = []
        #: A diff every dry run returns in place of the one worked out here.
        self.dry_run_diff = None
        #: How many cells a dashboard holds after a real apply, in place of
        #: the template's chart count.
        self.copy_cells = None
        self.update_cells = None
        #: Whether the reply to a real apply names the dashboard it made.
        self.reply_names_copy = True
        #: A function of the dashboard that gives the export reply.
        self.exporter = None
        #: Called after a real apply, to change what Cloud holds.
        self.after_apply = None
        #: A function of the reply to a real apply that gives the reply sent.
        self.edit_reply = None
        #: (method, path) -> (status, body), for every such request, or a
        #: list of them, one for each request until it runs out.
        self.fail = {}
        #: The same, from the first real apply on.
        self.fail_after_apply = {}
        #: Raised by the transport itself, as a broken connection would be.
        self.broken = None
        self.applied = False
        self._ids = itertools.count(1)

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def add(self, dashboard_id, name, cells=1, stack=None, meta=None,
            extra=()):
        self.dashboards[dashboard_id] = {
            "id": dashboard_id, "orgID": ORG, "name": name,
            "cells": [{"id": "c%d" % i} for i in range(cells)]}
        if stack:
            resources = [{"kind": "Dashboard", "resourceID": dashboard_id,
                          "templateMetaName": meta}] + list(extra)
            # As in Cloud, the event that makes a stack holds no resources,
            # and a later event holds what the stack was given.
            self.stacks.append({"id": stack, "orgID": ORG, "events": [
                {"eventType": "create"},
                {"eventType": "update", "resources": resources}]})

    def named(self, name):
        return [d for d in self.dashboards.values() if d["name"] == name]

    def requests(self, method, path=None):
        return [c for c in self.calls if c["method"] == method
                and (path is None or c["path"] == path)]

    def applies(self, dry_run=None):
        return [c["body"] for c in self.requests("POST", "/api/v2/templates/apply")
                if dry_run is None or c["body"]["dryRun"] is dry_run]

    def __call__(self, method, url, headers, data):
        try:
            return self._handle(method, url, headers, data)
        except AssertionError as exc:
            self.errors.append(exc)
            raise

    def _failure(self, key):
        for table in (self.fail, self.fail_after_apply if self.applied else {}):
            failure = table.get(key)
            if isinstance(failure, list):
                if failure:
                    return failure.pop(0)
            elif failure:
                return failure
        return None

    def _handle(self, method, url, headers, data):
        if self.broken is not None:
            raise self.broken
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        body = json.loads(data) if data else None
        self.calls.append({"method": method, "url": url, "path": parts.path,
                           "query": query, "body": body, "headers": headers})
        failure = self._failure((method, parts.path))
        if failure:
            status, text = failure
            return status, text.encode()
        status, reply = self._route(method, parts.path, query, body)
        return status, b"" if reply is None else json.dumps(reply).encode()

    @staticmethod
    def _held(stack):
        """What a stack holds, as Cloud reads it: the resources of its latest
        event that lists any."""
        for event in reversed(stack["events"]):
            if isinstance(event.get("resources"), list):
                return event["resources"]
        return []

    def _meta_of(self, dashboard_id):
        for stack in self.stacks:
            for resource in self._held(stack):
                if resource["resourceID"] == dashboard_id:
                    return resource["templateMetaName"]
        return "exported-name"

    def _route(self, method, path, query, body):
        if (method, path) == ("GET", "/api/v2/buckets"):
            assert query == {"name": "raw"}
            return 200, {"buckets": [{"id": "b1", "name": "raw",
                                      "orgID": ORG}]}
        if (method, path) == ("GET", "/api/v2/dashboards"):
            assert query["orgID"] == ORG
            limit = int(query["limit"])
            assert limit <= 100
            offset = int(query.get("offset", 0))
            listed = list(self.dashboards.values())[offset:offset + limit]
            return 200, {"dashboards": listed, "links": {}}
        if (method, path) == ("GET", "/api/v2/stacks"):
            assert query == {"orgID": ORG}
            return 200, {"stacks": self.stacks}
        if path.startswith("/api/v2/dashboards/"):
            dashboard_id = path.rsplit("/", 1)[1]
            if dashboard_id not in self.dashboards:
                return 404, {"code": "not found",
                             "message": "dashboard not found"}
            if method == "GET":
                return 200, self.dashboards[dashboard_id]
            if method == "DELETE":
                del self.dashboards[dashboard_id]
                return 204, None
        if (method, path) == ("POST", "/api/v2/templates/export"):
            assert set(body) == {"resources"}
            (resource,) = body["resources"]
            assert resource["kind"] == "Dashboard"
            dashboard = self.dashboards[resource["id"]]
            if self.exporter is not None:
                return 200, self.exporter(dashboard)
            return 200, fx.export_reply(self._meta_of(dashboard["id"]),
                                        dashboard["name"],
                                        len(dashboard["cells"]))
        if (method, path) == ("POST", "/api/v2/templates/apply"):
            return self._apply(body)
        raise AssertionError("unexpected request %s %s" % (method, path))

    def _apply(self, body):
        assert body["orgID"] == ORG
        (item,) = body["template"]["contents"]
        meta = item["metadata"]["name"]
        name = item["spec"]["name"]
        charts = len(item["spec"]["charts"])
        stack_id = body.get("stackID")
        held = None
        if stack_id:
            (stack,) = [s for s in self.stacks if s["id"] == stack_id]
            held = self._held(stack)[0]["resourceID"]
        if body["dryRun"]:
            if self.dry_run_diff is not None:
                return 200, {"diff": self.dry_run_diff, "summary": {}}
            if held:
                return 200, fx.apply_reply(meta, name, held, "exists")
            return 200, fx.apply_reply(meta, name, fx.ZERO_ID, "new")
        self.applied = True
        if held:
            cells = charts if self.update_cells is None else self.update_cells
            self.dashboards[held]["cells"] = [{"id": "c%d" % i}
                                              for i in range(cells)]
            reply = fx.apply_reply(meta, name, held, "exists",
                                   stack_id=stack_id, made_id=held)
        else:
            made = "made%d" % next(self._ids)
            stack_id = "stack-" + made
            cells = charts if self.copy_cells is None else self.copy_cells
            self.add(made, name, cells, stack_id, meta)
            named = self.reply_names_copy
            reply = fx.apply_reply(meta, name, made if named else fx.ZERO_ID,
                                   "new", stack_id=stack_id,
                                   made_id=made if named else None)
        if self.after_apply is not None:
            self.after_apply()
        if self.edit_reply is not None:
            reply = self.edit_reply(reply)
        return 201, reply


@pytest.fixture
def fake():
    cloud = FakeCloud()
    yield cloud
    assert cloud.errors == []


def _run(fake, *argv, **kwargs):
    kwargs.setdefault("environ", ENV)
    return deploy.main(list(argv), transport=fake, sleep=fake.sleep, **kwargs)


def _out(capsys):
    captured = capsys.readouterr()
    return captured.out + captured.err


def _in_stack(fake, stem="pi-health", dashboard_id="d1", stack="s1", **kw):
    fake.add(dashboard_id, _name(stem), stack=stack, meta=_meta(stem), **kw)


# -- updating in place ---------------------------------------------------------

def test_a_dashboard_in_its_stack_is_updated_in_place(fake, tmp_path, capsys):
    _in_stack(fake, cells=2)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 0

    assert [b["dryRun"] for b in fake.applies()] == [True, False]
    assert {b.get("stackID") for b in fake.applies()} == {"s1"}
    assert set(fake.dashboards) == {"d1"}
    assert len(fake.dashboards["d1"]["cells"]) == _charts("pi-health")
    assert fake.requests("DELETE") == []
    assert ("pi-health: updated dashboard d1 in place, in stack s1; backup "
            "pi-health-d1.json") in _out(capsys)


def test_the_live_dashboard_is_backed_up_before_it_changes(fake, tmp_path):
    _in_stack(fake, cells=3)
    backups = tmp_path / "backups"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0

    order = [(c["path"], (c["body"] or {}).get("dryRun")) for c in fake.calls]
    assert order.index(("/api/v2/templates/export", None)) < order.index(
        ("/api/v2/templates/apply", False))
    (export,) = fake.requests("POST", "/api/v2/templates/export")
    assert export["body"] == {"resources": [{"kind": "Dashboard", "id": "d1"}]}
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700
    (backup,) = backups.iterdir()
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    (item,) = json.loads(backup.read_text())
    assert item["spec"]["name"] == _name("pi-health")
    assert len(item["spec"]["charts"]) == 3


def test_a_backup_never_overwrites_an_earlier_one(fake, tmp_path):
    _in_stack(fake)
    backups = tmp_path / "backups"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0
    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0

    assert sorted(p.name for p in backups.iterdir()) == [
        "pi-health-d1-1.json", "pi-health-d1.json"]


def test_without_a_backup_dir_the_backups_go_under_the_temporary_directory_with_a_warning(
        fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(deploy.tempfile, "tempdir", str(tmp_path))
    _in_stack(fake)

    assert _run(fake, "pi-health") == 0

    (made,) = tmp_path.iterdir()
    assert stat.S_IMODE(made.stat().st_mode) == 0o700
    assert len(list(made.iterdir())) == 1
    out = _out(capsys)
    assert "backups go in %s" % made in out
    assert "a reboot can clear" in out
    assert "--backup-dir" in out


@pytest.mark.parametrize("exporter, reason", [
    (lambda d: fx.org_wide_export("pi-health", d["name"], len(d["cells"])),
     "the export holds 2 dashboards, not one"),
    (lambda d: fx.export_reply("x", d["name"], 1) * 2,
     "the export holds 2 dashboards, not one"),
    (lambda d: [], "the export holds 0 dashboards, not one"),
    (lambda d: {"kind": "Dashboard"}, "the export is not a template list"),
    (lambda d: [dict(fx.dashboard_object("x", d["name"], 1), kind="Bucket")],
     "the export holds 0 dashboards, not one"),
    (lambda d: fx.export_reply("x", d["name"], 1) + [
        fx.org_wide_export("x", d["name"], 1)[0]],
     "the export holds a Bucket beside the dashboard"),
    (lambda d: fx.export_reply("x", d["name"], 1) + [fx.label_object("loose")],
     "the export holds label 'loose', which the dashboard does not name"),
    (lambda d: fx.export_reply("x", d["name"], 1, labels=["solar"])
     + [fx.label_object("loose")],
     "the export holds label 'loose', which the dashboard does not name"),
    (lambda d: fx.export_reply("x", "Some other name", 1),
     "the export holds dashboard 'Some other name'"),
    (lambda d: fx.export_reply("x", d["name"], len(d["cells"]) + 1),
     "the export holds 2 charts, but the live dashboard holds 1 cells"),
])
def test_a_backup_that_is_not_exactly_the_one_dashboard_changes_nothing(
        fake, tmp_path, capsys, exporter, reason):
    _in_stack(fake)
    fake.exporter = exporter
    backups = tmp_path / "b"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 1

    assert fake.applies(dry_run=False) == []
    assert not backups.exists() or list(backups.iterdir()) == []
    out = _out(capsys)
    assert "pi-health: failed to back up dashboard d1, so changed nothing" in out
    assert reason in out


@pytest.mark.parametrize("labels", [["solar"], ["solar", "blind"]])
def test_a_backup_keeps_the_labels_the_dashboard_names(fake, tmp_path, labels):
    _in_stack(fake)
    fake.exporter = lambda d: fx.export_reply("x", d["name"], 1, labels)
    backups = tmp_path / "b"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0

    (backup,) = backups.iterdir()
    kinds = sorted(item["kind"] for item in json.loads(backup.read_text()))
    assert kinds == ["Dashboard"] + ["Label"] * len(labels)


def test_a_dashboard_whose_labels_the_export_leaves_out_is_backed_up(
        fake, tmp_path):
    _in_stack(fake)
    fake.exporter = lambda d: fx.export_reply("x", d["name"], 1, ["solar"])[1:]

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 0


def _labelled(name, associations, labels):
    dashboard = fx.dashboard_object("x", name, 1)
    dashboard["spec"]["associations"] = associations
    return labels + [dashboard]


def _label_named(value):
    label = fx.label_object("solar")
    label["metadata"]["name"] = value
    return label


@pytest.mark.parametrize("associations, labels, reason", [
    ([{"kind": "Label", "name": {"x": 1}}], [],
     "the dashboard names a label by {'x': 1}, not by a name"),
    ([{"kind": "Label", "name": ["solar"]}], [_label_named("solar")],
     "the dashboard names a label by ['solar'], not by a name"),
    ([{"kind": "Label"}], [_label_named(None)],
     "the dashboard names a label by None, not by a name"),
    ([{"kind": "Label", "name": ""}], [_label_named("")],
     "the dashboard names a label by '', not by a name"),
    ([{"kind": "Label", "name": "solar"}], [_label_named({"x": 1})],
     "the export holds a label with {'x': 1} for a name"),
    ([{"kind": "Label", "name": "solar"}], [_label_named(None)],
     "the export holds a label with None for a name"),
    ([{"kind": "Label", "name": "solar"}], [fx.label_object("solar"),
                                            {"kind": "Label"}],
     "the export holds a label with None for a name"),
])
def test_a_label_named_by_anything_but_a_string_fails_that_dashboard_alone(
        fake, tmp_path, capsys, associations, labels, reason):
    _in_stack(fake)
    _in_stack(fake, stem="garage-sok", dashboard_id="d2", stack="s2")
    bad = _labelled(_name("pi-health"), associations, labels)
    fake.exporter = lambda d: bad if d["id"] == "d1" else fx.export_reply(
        _meta("garage-sok"), d["name"], len(d["cells"]))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"),
                "pi-health", "garage-sok") == 1

    out = _out(capsys)
    assert ("pi-health: failed to back up dashboard d1, so changed nothing: "
            + reason) in out
    assert "garage-sok: updated dashboard d2 in place" in out
    assert [b["stackID"] for b in fake.applies(dry_run=False)] == ["s2"]


def test_a_live_dashboard_read_without_its_cells_changes_nothing(
        fake, tmp_path, capsys):
    _in_stack(fake)
    fake.fail[("GET", "/api/v2/dashboards/d1")] = (200, '{"id": "d1"}')

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies(dry_run=False) == []
    assert "the reply holds no cells list" in _out(capsys)


def test_an_update_that_leaves_the_wrong_cell_count_is_reported(
        fake, tmp_path, capsys):
    _in_stack(fake)
    fake.update_cells = 1

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert ("pi-health: applied, but dashboard d1 holds 1 cells, not %d; "
            "backup pi-health-d1.json" % _charts("pi-health")) in _out(capsys)


def test_an_update_whose_check_fails_says_the_change_is_applied(
        fake, tmp_path, capsys):
    _in_stack(fake)
    fake.fail_after_apply[("GET", "/api/v2/dashboards/d1")] = (
        404, '{"message": "dashboard not found"}')

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    out = _out(capsys)
    assert "pi-health: applied, but the check after it failed" in out
    assert "HTTP 404: dashboard not found" in out
    assert "dashboard d1, stack s1; backup pi-health-d1.json" in out


def test_an_update_whose_apply_fails_says_the_change_may_have_landed(
        fake, tmp_path, capsys):
    _in_stack(fake)
    fake.fail[("POST", "/api/v2/templates/apply")] = [
        (200, json.dumps(fx.apply_reply(_meta("pi-health"), _name("pi-health"),
                                        "d1", "exists"))),
        (500, json.dumps({"code": "internal error", "message":
                          "failed to apply: read:orgs/%s is unauthorized" % ORG}))]

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    out = _out(capsys)
    assert "pi-health: failed to apply, and the change may have landed" in out
    assert "HTTP 500: failed to apply: read:orgs/%s is unauthorized" % ORG in out
    assert "dashboard d1, stack s1; backup pi-health-d1.json" in out


def _with_errors(reply):
    return dict(reply, errors=[{"kind": "Dashboard", "reason": "bad chart"}])


def _naming_nothing(reply):
    return dict(reply, summary={"dashboards": []}, diff={"dashboards": []})


@pytest.mark.parametrize("edit, reason", [
    (_with_errors, 'the reply holds errors: [{"kind": "Dashboard", "reason": '
                   '"bad chart"}]'),
    (_naming_nothing, "the reply does not name dashboard d1"),
])
def test_an_update_whose_reply_is_not_clean_is_reported(
        fake, tmp_path, capsys, edit, reason):
    _in_stack(fake)
    fake.edit_reply = edit

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert ("pi-health: applied, but %s; dashboard d1, stack s1; backup "
            "pi-health-d1.json" % reason) in _out(capsys)


def test_an_update_reply_that_names_the_dashboard_in_its_diff_only_is_clean(
        fake, tmp_path):
    _in_stack(fake)
    fake.edit_reply = lambda reply: dict(reply, summary={"dashboards": []})

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 0


# -- replacing a dashboard in no stack ----------------------------------------

def test_a_dashboard_in_no_stack_is_replaced_by_a_copy_in_a_stack_of_its_own(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"), cells=3)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 0

    assert [b["dryRun"] for b in fake.applies()] == [True, False]
    assert all("stackID" not in b for b in fake.applies())
    (copy,) = fake.named(_name("garage-sok"))
    assert copy["id"] != "d1"
    assert len(copy["cells"]) == _charts("garage-sok")
    assert "d1" not in fake.dashboards
    assert deploy.stacks_holding(fake.stacks, copy["id"])
    paths = [c["path"] for c in fake.calls]
    assert paths.index("/api/v2/templates/export") < paths.index(
        "/api/v2/dashboards/" + copy["id"])
    assert paths.index("/api/v2/dashboards/" + copy["id"]) < paths.index(
        "/api/v2/dashboards/d1", paths.index("/api/v2/templates/export"))
    assert len(fake.requests("GET", "/api/v2/dashboards")) == 1
    assert ("garage-sok: replaced dashboard d1 with %s, in stack stack-%s; "
            "backup garage-sok-d1.json" % (copy["id"], copy["id"])
            ) in _out(capsys)


def test_a_reply_that_does_not_name_the_copy_falls_back_to_the_list(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.reply_names_copy = False

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 0

    (copy,) = fake.named(_name("garage-sok"))
    assert len(fake.requests("GET", "/api/v2/dashboards")) == 2
    assert "replaced dashboard d1 with %s" % copy["id"] in _out(capsys)


def test_a_copy_that_lacks_cells_leaves_the_old_dashboard_in_place(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"), cells=3)
    fake.copy_cells = _charts("garage-sok") - 1

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert "d1" in fake.dashboards
    assert fake.requests("DELETE") == []
    assert ("garage-sok: applied, but the copy holds %d cells, not %d; copy "
            "made1, stack stack-made1; kept dashboard d1; backup "
            "garage-sok-d1.json" % (_charts("garage-sok") - 1,
                                    _charts("garage-sok"))) in _out(capsys)


def test_a_failed_lookup_after_the_apply_says_the_change_is_applied(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.reply_names_copy = False
    fake.fail_after_apply[("GET", "/api/v2/dashboards")] = (
        503, "service unavailable")

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert "d1" in fake.dashboards
    assert fake.requests("DELETE") == []
    out = _out(capsys)
    assert ("garage-sok: applied, but the check after it failed: GET "
            "/api/v2/dashboards: HTTP 503: service unavailable; copy unknown, "
            "stack stack-made1; kept dashboard d1; backup garage-sok-d1.json"
            ) in out


def test_more_than_one_copy_after_the_apply_leaves_the_old_dashboard(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.reply_names_copy = False
    fake.after_apply = lambda: fake.add("other", _name("garage-sok"))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert "d1" in fake.dashboards
    assert fake.requests("DELETE") == []
    assert "Cloud lists 2 copies besides dashboard d1, not one" in _out(capsys)


def test_a_failed_delete_is_reported_with_both_dashboards(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.fail[("DELETE", "/api/v2/dashboards/d1")] = (
        403, json.dumps({"code": "forbidden",
                         "message": "write:dashboards denied"}))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    out = _out(capsys)
    assert ("garage-sok: applied, but deleting dashboard d1 failed: DELETE "
            "/api/v2/dashboards/d1: HTTP 403: write:dashboards denied; copy "
            "made1, stack stack-made1; the old dashboard d1 may be gone; "
            "backup garage-sok-d1.json") in out
    assert "kept dashboard d1" not in out


def test_a_replacement_whose_reply_holds_errors_keeps_the_old_dashboard(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.edit_reply = _with_errors

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert "d1" in fake.dashboards
    assert fake.requests("DELETE") == []
    assert ("garage-sok: applied, but the reply holds errors: " in
            _out(capsys))


def test_a_replacement_whose_apply_fails_says_the_change_may_have_landed(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.fail[("POST", "/api/v2/templates/apply")] = [
        (200, json.dumps(fx.apply_reply("m", "n", fx.ZERO_ID, "new"))),
        (500, '{"message": "internal error"}')]

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert "d1" in fake.dashboards
    assert ("garage-sok: failed to apply, and the change may have landed: "
            "POST /api/v2/templates/apply: HTTP 500: internal error; look for "
            "a copy beside dashboard d1, which is kept; backup "
            "garage-sok-d1.json") in _out(capsys)


def test_the_copy_is_named_by_the_summary_of_the_apply_reply():
    reply = fx.apply_reply("m", "n", fx.ZERO_ID, "new", stack_id="s9",
                           made_id="d9")

    assert deploy.made_by_apply(reply, "d1") == ("d9", "s9")


@pytest.mark.parametrize("reply", [
    {},
    fx.apply_reply("m", "n", fx.ZERO_ID, "new"),
    fx.apply_reply("m", "n", "d8", "new", made_id="d9"),
    fx.apply_reply("m", "n", "d1", "new", made_id="d1"),
])
def test_a_reply_that_names_no_one_copy_names_none(reply):
    assert deploy.made_by_apply(reply, "d1")[0] is None


# -- skipping -----------------------------------------------------------------

def test_two_live_copies_are_skipped_untouched(fake, tmp_path, capsys):
    fake.add("d1", _name("pi-health"))
    fake.add("d2", _name("pi-health"))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert fake.requests("POST", "/api/v2/templates/export") == []
    assert set(fake.dashboards) == {"d1", "d2"}
    assert ("pi-health: skipped: Cloud has 2 dashboards named %r; delete all "
            "but one" % _name("pi-health")) in _out(capsys)


def test_a_dashboard_missing_from_cloud_is_skipped(fake, tmp_path, capsys):
    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert ("pi-health: skipped: Cloud has no dashboard named %r; import it "
            "once by hand" % _name("pi-health")) in _out(capsys)


def test_a_stack_that_knows_the_dashboard_by_another_meta_name_is_skipped(
        fake, tmp_path, capsys):
    fake.add("d1", _name("pi-health"), stack="s1", meta="some-other-name")

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert ("pi-health: skipped: stack s1 knows dashboard d1 as "
            "'some-other-name', the file as %r" % _meta("pi-health")
            ) in _out(capsys)


def test_a_stack_that_holds_more_than_the_dashboard_is_skipped(
        fake, tmp_path, capsys):
    _in_stack(fake, extra=[{"kind": "Bucket", "resourceID": "b1",
                            "templateMetaName": "raw"}])

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert "pi-health: skipped: stack s1 holds more than dashboard d1" in (
        _out(capsys))


def test_a_dashboard_in_two_stacks_is_skipped(fake, tmp_path, capsys):
    _in_stack(fake)
    fake.stacks.append({"id": "s2", "events": [{"resources": [
        {"kind": "Dashboard", "resourceID": "d1",
         "templateMetaName": _meta("pi-health")}]}]})

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert "pi-health: skipped: dashboard d1 is in 2 stacks" in _out(capsys)


def _resource(dashboard_id, meta, kind="Dashboard"):
    return {"kind": kind, "resourceID": dashboard_id, "templateMetaName": meta}


def test_a_stack_is_read_from_its_latest_event_that_holds_resources(
        fake, tmp_path, capsys):
    fake.add("d1", _name("pi-health"))
    fake.stacks.append({"id": "s1", "events": [
        {"eventType": "create", "resources": []},
        {"eventType": "update", "resources": [_resource("d1", "older-name")]},
        {"eventType": "update",
         "resources": [_resource("d1", _meta("pi-health"))]},
        {"eventType": "update", "resources": None}]})

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 0

    assert {b.get("stackID") for b in fake.applies()} == {"s1"}
    assert "pi-health: updated dashboard d1 in place, in stack s1" in (
        _out(capsys))


@pytest.mark.parametrize("events", [
    [{"eventType": "create"}],
    [{"eventType": "create", "resources": None}],
    [{"eventType": "create"}, {"eventType": "update", "resources": []}],
])
def test_a_stack_whose_events_hold_no_resources_holds_nothing(events):
    stack = {"id": "s1", "events": events}

    assert deploy.stack_problem(stack) is None
    assert deploy.last_resources(stack) == []
    assert deploy.stacks_holding([stack], "d1") == []


@pytest.mark.parametrize("stack, problem", [
    ({"id": "s1"}, "holds no events"),
    ({"id": "s1", "events": None}, "holds no events"),
    ({"id": "s1", "events": []}, "holds no events"),
    ({"id": "s1", "events": {"resources": []}}, "holds no events"),
    ({"id": "s1", "events": ["create"]}, "holds an event that is not an object"),
    ({"id": "s1", "events": [{"resources": "d1"}]},
     "holds an event whose resources are not a list of objects"),
    ({"id": "s1", "events": [{"resources": ["d1"]}]},
     "holds an event whose resources are not a list of objects"),
])
def test_a_stack_in_another_shape_stops_the_deploy(
        fake, tmp_path, capsys, stack, problem):
    _in_stack(fake, stack="s0")
    fake.stacks.append(stack)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert ("cannot read Cloud: GET /api/v2/stacks: stack s1 " + problem
            in _out(capsys))


def test_a_stack_that_holds_another_kind_under_the_dashboards_id_does_not_hold_it():
    stack = {"id": "s1", "events": [
        {"resources": [_resource("d1", "pi-health", kind="Variable")]}]}
    template = deploy.Template("pi-health", [], "pi-health", "Pi health", 1)

    assert deploy.stacks_holding([stack], "d1") == []
    assert deploy.decide(template, [{"id": "d1", "name": "Pi health"}],
                         [stack]).action == deploy.REPLACE


def test_a_built_name_listed_in_the_cloud_directory_is_skipped(
        fake, tmp_path, capsys):
    kept = tmp_path / "cloud"
    kept.mkdir()
    (kept / "kept.json").write_text(json.dumps(
        fx.export_reply("kept-by-hand", _name("pi-health"), 1)))
    _in_stack(fake)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health",
                cloud_directory=kept) == 1

    assert fake.applies() == []
    assert fake.requests("POST", "/api/v2/templates/export") == []
    assert fake.requests("DELETE") == []
    assert ("pi-health: skipped: a dashboard kept in Cloud has the name %r"
            % _name("pi-health")) in _out(capsys)


EXISTS = {"kind": "Dashboard", "id": "d1", "stateStatus": "exists"}


@pytest.mark.parametrize("diff, reason", [
    ({"dashboards": []}, "the dry run shows 0 dashboards, not one"),
    ({}, "the dry run shows 0 dashboards, not one"),
    ({"dashboards": [{"kind": "Dashboard", "id": fx.ZERO_ID,
                      "stateStatus": "new"}]},
     "the dry run shows the dashboard as 'new', not 'exists'"),
    ({"dashboards": [EXISTS, {"kind": "Dashboard", "id": "d9",
                              "stateStatus": "remove"}]},
     "the dry run shows 2 dashboards, not one"),
    ({"dashboards": [dict(EXISTS, id="d9")]},
     "the dry run changes dashboard d9, not d1"),
    ({"dashboards": [{"kind": "Dashboard", "stateStatus": "exists"}]},
     "the dry run changes dashboard None, not d1"),
    ({"dashboards": [EXISTS], "buckets": [{"stateStatus": "remove"}]},
     "the dry run also changes buckets"),
])
def test_an_update_stops_unless_the_dry_run_shows_one_existing_dashboard(
        fake, tmp_path, diff, reason, capsys):
    _in_stack(fake)
    fake.dry_run_diff = diff

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert len(fake.applies(dry_run=True)) == 1
    assert fake.applies(dry_run=False) == []
    assert fake.requests("POST", "/api/v2/templates/export") == []
    assert fake.requests("DELETE") == []
    assert "pi-health: skipped: " + reason in _out(capsys)


def test_a_replacement_stops_unless_the_dry_run_shows_one_dashboard_of_its_own(
        fake, tmp_path, capsys):
    fake.add("d1", _name("garage-sok"))
    fake.dry_run_diff = {"dashboards": [EXISTS]}

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert fake.applies(dry_run=False) == []
    assert fake.requests("DELETE") == []
    assert ("garage-sok: skipped: the dry run shows the dashboard as "
            "'exists', not 'new'") in _out(capsys)


def test_one_dashboard_skipped_beside_one_deployed_exits_1_with_both_lines(
        fake, tmp_path, capsys):
    _in_stack(fake)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"),
                "pi-health", "garage-sok") == 1

    out = _out(capsys)
    assert "pi-health: updated dashboard d1 in place" in out
    assert "garage-sok: skipped: Cloud has no dashboard named" in out


# -- a dry run ------------------------------------------------------------------

def test_a_dry_run_changes_nothing(fake, tmp_path, capsys):
    _in_stack(fake)
    fake.add("d2", _name("garage-sok"))
    before = json.loads(json.dumps(fake.dashboards))
    backups = tmp_path / "backups"

    assert _run(fake, "--dry-run", "--backup-dir", str(backups),
                "pi-health", "garage-sok") == 0

    assert [b["dryRun"] for b in fake.applies()] == [True, True]
    assert fake.requests("DELETE") == []
    assert fake.requests("POST", "/api/v2/templates/export") == []
    assert fake.dashboards == before
    assert not backups.exists()
    out = _out(capsys)
    assert "pi-health: would update dashboard d1 in place, in stack s1" in out
    assert "garage-sok: would replace dashboard d2" in out


# -- reading Cloud ----------------------------------------------------------------

@pytest.mark.parametrize("path, reply, reason", [
    ("/api/v2/buckets", "{}",
     "GET /api/v2/buckets: the reply holds no buckets list"),
    ("/api/v2/buckets",
     '{"buckets": [{"name": "raw", "orgID": "a"}, {"name": "raw", "orgID": "b"}]}',
     "the token sees 2 organizations with a bucket named raw, not one"),
    ("/api/v2/buckets", '{"buckets": []}',
     "the token sees 0 organizations with a bucket named raw, not one"),
    ("/api/v2/buckets", '{"buckets": [{"name": "raw", "orgID": {"id": 1}}]}',
     "GET /api/v2/buckets: a bucket named raw has no organization id"),
    ("/api/v2/dashboards", '{"dashboards": [{"id": ["d1"], "name": "x"}]}',
     "GET /api/v2/dashboards: the list holds a dashboard with no id"),
    ("/api/v2/dashboards", '{"dashboards": [{"name": "x"}]}',
     "GET /api/v2/dashboards: the list holds a dashboard with no id"),
    ("/api/v2/dashboards", '{"links": {}}',
     "GET /api/v2/dashboards: the reply holds no dashboards list"),
    ("/api/v2/stacks", '{"stacks": null}',
     "GET /api/v2/stacks: the reply holds no stacks list"),
    ("/api/v2/stacks", "stacks", "GET /api/v2/stacks: the reply is not JSON"),
])
def test_a_read_without_the_expected_list_stops_the_deploy(
        fake, tmp_path, capsys, path, reply, reason):
    _in_stack(fake)
    fake.fail[("GET", path)] = (200, reply)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert "cannot read Cloud: " + reason in _out(capsys)


def test_the_dashboard_list_is_read_page_by_page(fake):
    for n in range(230):
        fake.add("d%03d" % n, "dashboard %d" % n)
    cloud = deploy.Cloud("https://cloud.example", TOKEN, fake)

    listed = cloud.dashboards(ORG)

    assert len(listed) == 230
    assert [c["query"].get("offset") for c in fake.requests("GET")] == [
        None, "100", "200"]


def test_a_full_page_that_repeats_the_last_one_stops_the_deploy(fake):
    for n in range(100):
        fake.add("d%03d" % n, "dashboard %d" % n)

    pages = []

    def same_page_every_time(method, url, headers, data):
        pages.append(url)
        assert len(pages) <= 5, "the paging does not end"
        return fake("GET", url.split("&offset")[0], headers, data)

    cloud = deploy.Cloud("https://cloud.example", TOKEN, same_page_every_time)

    with pytest.raises(deploy.DeployError, match="cannot be read whole"):
        cloud.dashboards(ORG)
    assert len(pages) == 2


def test_a_busy_read_is_tried_again_after_a_short_wait(fake):
    fake.fail[("GET", "/api/v2/stacks")] = [(429, "slow down")]
    cloud = deploy.Cloud("https://cloud.example", TOKEN, fake, fake.sleep)

    assert cloud.stacks(ORG) == []

    assert len(fake.requests("GET", "/api/v2/stacks")) == 2
    assert fake.sleeps == [deploy.BACKOFF]


def test_a_read_that_stays_busy_fails_after_a_bounded_number_of_tries(fake):
    fake.fail[("GET", "/api/v2/stacks")] = (503, "unavailable")
    cloud = deploy.Cloud("https://cloud.example", TOKEN, fake, fake.sleep)

    with pytest.raises(deploy.DeployError, match="HTTP 503: unavailable"):
        cloud.stacks(ORG)

    assert len(fake.requests("GET")) == deploy.ATTEMPTS
    assert fake.sleeps == [deploy.BACKOFF * 2 ** n
                           for n in range(deploy.ATTEMPTS - 1)]


def test_a_change_is_never_tried_again(fake):
    fake.fail[("POST", "/api/v2/templates/apply")] = (503, "unavailable")
    cloud = deploy.Cloud("https://cloud.example", TOKEN, fake, fake.sleep)

    with pytest.raises(deploy.DeployError):
        cloud.apply(ORG, [], dry_run=False)

    assert len(fake.applies()) == 1
    assert fake.sleeps == []


def test_a_change_that_answers_with_no_json_is_an_error(fake):
    fake.fail[("POST", "/api/v2/templates/apply")] = (201, "<html>ok</html>")
    cloud = deploy.Cloud("https://cloud.example", TOKEN, fake)

    with pytest.raises(deploy.DeployError, match="the reply is not JSON"):
        cloud.apply(ORG, [], dry_run=True)


def test_a_failed_assertion_in_the_transport_is_not_hidden(fake):
    def asserting(method, url, headers, data):
        raise AssertionError("the transport saw a request it should not")

    cloud = deploy.Cloud("https://cloud.example", TOKEN, asserting)

    with pytest.raises(AssertionError):
        cloud.stacks(ORG)


# -- errors and the token --------------------------------------------------------

def test_the_token_goes_only_in_the_authorization_header(fake, tmp_path):
    _in_stack(fake)
    fake.add("d2", _name("garage-sok"))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"),
                "pi-health", "garage-sok") == 0

    assert fake.calls
    for call in fake.calls:
        assert TOKEN not in call["url"]
        assert TOKEN not in json.dumps(call["body"])
        assert call["headers"]["Authorization"] == "Token " + TOKEN
        others = {k: v for k, v in call["headers"].items()
                  if k != "Authorization"}
        assert TOKEN not in json.dumps(others)
    for backup in (tmp_path / "b").iterdir():
        assert TOKEN not in backup.read_text()


def _echoes_the_token_in_an_error(fake):
    _in_stack(fake)
    fake.fail[("POST", "/api/v2/templates/apply")] = (
        401, json.dumps({"code": "unauthorized",
                         "message": "token %s is unauthorized" % TOKEN}))


def _echoes_the_token_where_the_error_is_cut(fake):
    _in_stack(fake)
    fake.fail[("POST", "/api/v2/templates/apply")] = (
        400, "x" * (deploy.ERROR_TEXT - 10) + TOKEN)


def _breaks_the_connection_with_the_token_in_the_text(fake):
    fake.broken = OSError("connection reset while sending %s" % TOKEN)


def _succeeds(fake):
    _in_stack(fake)
    fake.add("d2", _name("garage-sok"))


def _rejects_the_org_lookup_with_the_token_in_the_text(fake):
    fake.fail[("GET", "/api/v2/buckets")] = (403, "bad token " + TOKEN)


def _spells_the_token_in_json_escapes(fake):
    _in_stack(fake)
    escaped = "".join("\\u%04x" % ord(c) for c in TOKEN)
    fake.fail[("POST", "/api/v2/templates/apply")] = (
        401, '{"message": "token %s is unauthorized"}' % escaped)


def _names_the_token_in_the_reply_errors(fake):
    _in_stack(fake)
    fake.edit_reply = lambda reply: dict(reply, errors=["token " + TOKEN])


def _token_pieces(size=6, token=TOKEN):
    return {token[i:i + size] for i in range(len(token) - size + 1)}


#: A token Cloud could issue that JSON spells with escapes: it holds a quote
#: and a backslash, both printable.
QUOTED_TOKEN = 'tQ7z"K2mP9x\\L4vB8nR3wY6cH1jF5dG0sA'


def _shows_no_part_of(token, out):
    escaped = json.dumps(token)[1:-1]
    pieces = _token_pieces(token=token) | _token_pieces(token=escaped)
    return [piece for piece in pieces if piece in out] == []


def _escaped(token):
    return "".join("\\u%04x" % ord(c) for c in token)


def test_an_error_text_masks_a_token_spelled_in_json_escapes():
    raw = ('{"message": "token %s is unauthorized"}' % _escaped(TOKEN)).encode()

    assert deploy._error_text(raw, TOKEN) == "token <token> is unauthorized"


def test_an_error_reply_with_no_message_is_shown_whole_and_masked():
    raw = ('{"code": "invalid", "détail": "token %s"}'
           % _escaped(TOKEN)).encode()

    assert deploy._error_text(raw, TOKEN) == (
        '{"code": "invalid", "détail": "token <token>"}')


@pytest.mark.parametrize("reply", [
    {"errors": ["token " + QUOTED_TOKEN]},
    {"errors": [{"reason": "token " + QUOTED_TOKEN}]},
    {"errors": [{"token " + QUOTED_TOKEN: "as a key"}]},
])
def test_a_token_with_a_quote_or_a_backslash_is_masked_in_the_reply_errors(
        reply):
    problem = deploy.apply_problem(reply, QUOTED_TOKEN)

    assert problem.startswith("the reply holds errors: ")
    assert "<token>" in problem
    assert _shows_no_part_of(QUOTED_TOKEN, problem)


def test_a_token_with_a_quote_or_a_backslash_is_masked_in_an_error_reply():
    raw = json.dumps({"code": "invalid",
                      "detail": "token " + QUOTED_TOKEN}).encode()

    text = deploy._error_text(raw, QUOTED_TOKEN)

    assert text == '{"code": "invalid", "detail": "token <token>"}'


def _in_place(fake):
    _in_stack(fake)
    return "pi-health"


def _in_no_stack(fake):
    fake.add("d1", _name("garage-sok"))
    return "garage-sok"


@pytest.mark.parametrize("setup", [_in_place, _in_no_stack])
def test_a_token_across_the_cut_of_the_reply_errors_never_shows(
        fake, tmp_path, capsys, setup):
    stem = setup(fake)
    fake.edit_reply = lambda reply: dict(
        reply, errors=["x" * (deploy.ERROR_TEXT - 10) + TOKEN])

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), stem) == 1

    out = _out(capsys)
    assert "%s: applied, but the reply holds errors: " % stem in out
    assert _shows_no_part_of(TOKEN, out)


@pytest.mark.parametrize("setup", [_in_place, _in_no_stack])
def test_a_token_with_a_quote_or_a_backslash_never_shows_through_a_run(
        fake, tmp_path, capsys, setup):
    stem = setup(fake)
    fake.edit_reply = lambda reply: dict(
        reply, errors=[{"detail": "token " + QUOTED_TOKEN}])

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), stem,
                environ=dict(ENV, INFLUX_WRITE_TOKEN=QUOTED_TOKEN)) == 1

    out = _out(capsys)
    assert "<token>" in out
    assert _shows_no_part_of(QUOTED_TOKEN, out)


def test_a_token_with_a_quote_or_a_backslash_never_shows_in_an_error_with_no_message(
        fake, tmp_path, capsys):
    _in_stack(fake)
    fake.fail[("POST", "/api/v2/templates/apply")] = (
        400, json.dumps({"code": "invalid", "detail": "token " + QUOTED_TOKEN}))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health",
                environ=dict(ENV, INFLUX_WRITE_TOKEN=QUOTED_TOKEN)) == 1

    out = _out(capsys)
    assert '"detail": "token <token>"' in out
    assert _shows_no_part_of(QUOTED_TOKEN, out)


@pytest.mark.parametrize("setup", [
    _succeeds, _echoes_the_token_in_an_error,
    _echoes_the_token_where_the_error_is_cut,
    _breaks_the_connection_with_the_token_in_the_text,
    _rejects_the_org_lookup_with_the_token_in_the_text,
    _spells_the_token_in_json_escapes,
    _names_the_token_in_the_reply_errors])
@pytest.mark.parametrize("dry_run", [False, True])
def test_no_part_of_the_token_appears_in_any_output(
        fake, tmp_path, capsys, setup, dry_run):
    setup(fake)
    argv = ["--backup-dir", str(tmp_path / "b"), "pi-health", "garage-sok"]
    if dry_run:
        argv.insert(0, "--dry-run")

    _run(fake, *argv)

    out = _out(capsys)
    assert out.strip()
    assert [piece for piece in _token_pieces() if piece in out] == []


def test_a_token_given_as_a_name_is_not_echoed(fake, capsys):
    assert _run(fake, TOKEN) == 2

    assert TOKEN not in _out(capsys)
    assert fake.calls == []


REFUSED_TOKEN = ("INFLUX_WRITE_TOKEN holds whitespace or a control character; "
                 "write the token into its file again without them\n")


@pytest.mark.parametrize("token", [
    TOKEN + "\r", TOKEN + "\n", " " + TOKEN, TOKEN[:8] + " " + TOKEN[8:],
    TOKEN + "\t", TOKEN[:8] + "\x1b" + TOKEN[8:], TOKEN + "\x7f", " ", "o ",
    "a\n"])
def test_a_token_with_whitespace_or_a_control_character_is_refused_in_fixed_words(
        fake, capsys, token):
    environ = dict(ENV, INFLUX_WRITE_TOKEN=token)

    assert _run(fake, "pi-health", environ=environ) == 2

    assert fake.calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == REFUSED_TOKEN


def test_without_credentials_in_the_environment_nothing_is_sent(fake, capsys):
    assert _run(fake, "pi-health", environ={}) == 2

    assert fake.calls == []
    assert "INFLUX_WRITE_TOKEN" in capsys.readouterr().err


def test_a_host_without_https_is_refused_before_the_token_is_sent(
        fake, capsys):
    environ = dict(ENV, INFLUX_HOST="http://cloud.example")

    assert _run(fake, "pi-health", environ=environ) == 2

    assert fake.calls == []
    assert "INFLUX_HOST must start with https://" in _out(capsys)


# -- what is targeted ---------------------------------------------------------------

def test_the_default_targets_are_the_built_dashboards():
    assert set(deploy.select([])) == set(BUILT)


def test_no_default_target_is_a_dashboard_kept_in_cloud():
    for path in deploy.select([]):
        assert path.parent == DASHBOARDS
        assert CLOUD_DIR not in path.parents


@pytest.mark.parametrize("name", sorted(
    [p.stem for p in CLOUD_DIR.glob("*.json")]
    + [p.name for p in CLOUD_DIR.glob("*.json")]
    + ["cloud/" + p.name for p in CLOUD_DIR.glob("*.json")]
    + [str(p) for p in CLOUD_DIR.glob("*.json")]))
def test_naming_a_dashboard_kept_in_cloud_is_refused_before_any_request(
        fake, name, capsys):
    assert _run(fake, name) == 2

    assert fake.calls == []
    assert "is not a built dashboard" in capsys.readouterr().err


def test_a_full_deploy_never_applies_a_dashboard_kept_in_cloud(fake, tmp_path):
    kept = deploy.cloud_names()
    assert kept
    for n, name in enumerate(sorted(kept)):
        fake.add("cloud%d" % n, name)
    for n, stem in enumerate(sorted(p.stem for p in deploy.select([]))):
        fake.add("built%d" % n, _name(stem), stack="s%d" % n, meta=_meta(stem))

    assert _run(fake, "--backup-dir", str(tmp_path / "b")) == 0

    applied = {b["template"]["contents"][0]["spec"]["name"]
               for b in fake.applies()}
    assert applied and not applied & kept
    exported = {c["body"]["resources"][0]["id"]
                for c in fake.requests("POST", "/api/v2/templates/export")}
    assert not any(e.startswith("cloud") for e in exported)
    assert all("cloud%d" % n in fake.dashboards for n in range(len(kept)))


def test_a_built_dashboard_named_like_one_kept_in_cloud_is_skipped():
    template = deploy.Template("x", [], "x", "Load controller", 1)
    live = [{"id": "d1", "name": "Load controller"}]

    plan = deploy.decide(template, live, [], protected={"Load controller"})

    assert plan.action == deploy.SKIP
    assert plan.reason == "a dashboard kept in Cloud has the name 'Load controller'"


def test_a_missing_cloud_directory_stops_the_deploy(fake, tmp_path, capsys):
    assert _run(fake, "pi-health", cloud_directory=tmp_path / "gone") == 2

    assert fake.calls == []
    assert "the dashboards kept in Cloud are not known" in _out(capsys)


@pytest.mark.parametrize("text, reason", [
    ('{"kind": "Dashboard"}', "is not a template list"),
    ("[]", "holds no dashboard with a spec.name"),
    ('[{"kind": "Dashboard", "spec": {}}]', "holds no dashboard with a spec.name"),
    ("[", "cannot read"),
])
def test_a_cloud_file_that_cannot_be_read_stops_the_deploy(
        fake, tmp_path, capsys, text, reason):
    (tmp_path / "kept.json").write_text(text)

    assert _run(fake, "pi-health", cloud_directory=tmp_path) == 2

    assert fake.calls == []
    assert reason in _out(capsys)


def test_an_empty_selection_exits_2_with_a_message(fake, tmp_path, capsys):
    assert _run(fake, directory=tmp_path) == 2

    assert fake.calls == []
    assert "holds no built dashboard to deploy" in _out(capsys)


@pytest.mark.parametrize("text, reason", [
    ("{", "cannot read bad.json"),
    ("{}", "bad.json does not hold exactly one template object"),
    ("[1, 2]", "bad.json does not hold exactly one template object"),
    ('[{"kind": "Dashboard", "metadata": {"name": "bad"}, "spec": {}}]',
     "bad.json is not a dashboard template"),
])
def test_a_bad_template_file_fails_alone(fake, tmp_path, capsys, text, reason):
    (tmp_path / "bad.json").write_text(text)
    (tmp_path / "pi-health.json").write_text(
        (DASHBOARDS / "pi-health.json").read_text())
    _in_stack(fake)

    assert _run(fake, "--backup-dir", str(tmp_path / "b"),
                directory=tmp_path) == 1

    out = _out(capsys)
    assert "bad: failed: " + reason in out
    assert "pi-health: updated dashboard d1 in place" in out


# -- the transport ------------------------------------------------------------------

class _Recorder(http.server.BaseHTTPRequestHandler):
    routes = {}
    seen = None

    def log_message(self, *args):
        pass

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.seen.append((self.command, self.path,
                          self.headers.get("Authorization")))
        status, headers, body = self.routes.get(
            self.path, (404, {}, b'{"code": "not found", "message": "no such thing"}'))
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = _answer


@pytest.fixture
def servers():
    """Two servers on the loopback address. Each records what it receives."""
    started = []

    def start(routes):
        handler = type("Handler", (_Recorder,), {"routes": routes, "seen": []})
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started.append(server)
        return "http://127.0.0.1:%d" % server.server_address[1], handler.seen

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def test_the_transport_returns_a_reply_and_sends_the_header(servers):
    base, seen = servers({"/ok": (200, {}, b'{"a": 1}')})

    assert deploy.urllib_transport("GET", base + "/ok",
                                   {"Authorization": "Token " + TOKEN},
                                   None) == (200, b'{"a": 1}')
    assert seen == [("GET", "/ok", "Token " + TOKEN)]


def test_the_transport_returns_an_error_status_with_its_body(servers):
    base, _seen = servers({})

    status, body = deploy.urllib_transport("POST", base + "/missing", {}, b"{}")

    assert status == 404
    assert json.loads(body)["message"] == "no such thing"


def test_an_error_status_becomes_a_plain_error(servers):
    base, _seen = servers({})
    cloud = deploy.Cloud(base, TOKEN)

    with pytest.raises(deploy.DeployError) as raised:
        cloud.call("GET", "/missing")

    assert str(raised.value) == "GET /missing: HTTP 404: no such thing"


def test_a_redirect_is_not_followed_and_the_header_goes_nowhere_else(servers):
    elsewhere, seen_elsewhere = servers({"/catch": (200, {}, b"{}")})
    base, seen = servers({"/redir": (302, {"Location": elsewhere + "/catch"},
                                     b"")})
    cloud = deploy.Cloud(base, TOKEN)

    with pytest.raises(deploy.DeployError, match="HTTP 302"):
        cloud.call("GET", "/redir")

    assert [path for _method, path, _auth in seen] == ["/redir"]
    assert seen_elsewhere == []


def test_a_refused_connection_becomes_a_plain_error():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    cloud = deploy.Cloud("http://127.0.0.1:%d" % port, TOKEN)

    with pytest.raises(deploy.DeployError, match="GET /api/v2/stacks"):
        cloud.call("GET", "/api/v2/stacks")



@pytest.mark.parametrize("setup", [_in_place, _in_no_stack])
def test_reply_text_the_terminal_cannot_show_prints_as_escapes(
        fake, tmp_path, monkeypatch, setup):
    """A lone surrogate or a character outside the terminal's encoding must
    not stop the run before the line that names the dashboard."""
    import io
    stem = setup(fake)
    fake.edit_reply = lambda reply: dict(reply, errors=["odd \ud800 é"])
    raw = io.BytesIO()
    monkeypatch.setattr(
        "sys.stdout", io.TextIOWrapper(raw, encoding="ascii", errors="strict"))

    status = _run(fake, "--backup-dir", str(tmp_path / "b"), stem)

    sys.stdout.flush()
    text = raw.getvalue().decode("ascii")
    assert status == 1
    assert "%s: applied, but the reply holds errors: " % stem in text
    assert "\\ud800" in text


@pytest.mark.parametrize("live,spelled", [
    ("11a1ff6b754e8000", 1270577406889852928),
    ("11a1ff6b754e8000", "1270577406889852928"),
    ("11d685dc881af000", "1285361925883621376"),
    ("11A1FF6B754E8000", "11a1ff6b754e8000"),
    ("d1", "d1")])
def test_a_dashboard_id_matches_across_the_hex_and_decimal_spellings(
        live, spelled):
    assert deploy.canonical_id(live) == deploy.canonical_id(spelled)


def test_different_dashboard_ids_do_not_match_in_either_spelling():
    assert (deploy.canonical_id("11a1ff6b754e8000")
            != deploy.canonical_id("1285361925883621376"))
    assert (deploy.canonical_id("11a1ff6b754e8000")
            != deploy.canonical_id("11a1ff6b754e8001"))


def test_a_dry_run_that_names_the_dashboard_in_decimal_is_accepted():
    plan = deploy.Plan(deploy.UPDATE, dashboard_id="11a1ff6b754e8000",
                       stack_id="stack1")
    reply = {"diff": {"dashboards": [
        {"kind": "Dashboard", "id": "1270577406889852928",
         "stateStatus": "exists"}]}}
    assert deploy.dry_run_problem(plan, reply) is None


def test_a_dry_run_that_names_another_dashboard_is_refused():
    plan = deploy.Plan(deploy.UPDATE, dashboard_id="11a1ff6b754e8000",
                       stack_id="stack1")
    reply = {"diff": {"dashboards": [
        {"kind": "Dashboard", "id": "1285361925883621376",
         "stateStatus": "exists"}]}}
    assert "not 11a1ff6b754e8000" in deploy.dry_run_problem(plan, reply)


def test_a_dry_run_that_names_the_dashboard_by_a_json_number_is_accepted():
    plan = deploy.Plan(deploy.UPDATE, dashboard_id="11a1ff6b754e8000",
                       stack_id="stack1")
    reply = {"diff": {"dashboards": [
        {"kind": "Dashboard", "id": 1270577406889852928,
         "stateStatus": "exists"}]}}
    assert deploy.dry_run_problem(plan, reply) is None


def test_an_apply_reply_names_the_dashboard_by_a_json_number():
    reply = {"summary": {"dashboards": [{"id": 1270577406889852928}]}}
    assert deploy.reply_ids(reply) == {"11a1ff6b754e8000"}
    assert deploy.apply_problem(reply, "secret", "11a1ff6b754e8000") is None

"""docs/dashboards/deploy.py puts the built dashboards into InfluxDB Cloud,
changes a dashboard only after Cloud's dry run shows the one expected
change, backs it up first, and never touches a dashboard kept in Cloud.

Every test runs against a fake Cloud, so none reaches the network.
"""

import importlib.util
import itertools
import json
import os
import pathlib
import stat
import urllib.parse

import pytest

from tests.test_dashboards import BUILT

REPO = pathlib.Path(__file__).resolve().parent.parent
DASHBOARDS = REPO / "docs" / "dashboards"
CLOUD_DIR = DASHBOARDS / "cloud"

_spec = importlib.util.spec_from_file_location(
    "dashboards_deploy", str(DASHBOARDS / "deploy.py"))
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

TOKEN = "tok-Zq8wexample-secret-value=="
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
    """Enough of the Cloud API for a deploy, kept in memory."""

    def __init__(self):
        self.dashboards = {}
        self.stacks = []
        self.calls = []
        #: A diff every dry run returns in place of the one worked out here.
        self.dry_run_diff = None
        #: How many cells a dashboard made by an apply holds, in place of
        #: the template's chart count.
        self.copy_cells = None
        #: (method, path) -> (status, body) for a request that fails.
        self.fail = {}
        #: Raised by the transport itself, as a broken connection would be.
        self.broken = None
        self._ids = itertools.count(1)

    def add(self, dashboard_id, name, cells=1, stack=None, meta=None,
            extra=()):
        self.dashboards[dashboard_id] = {
            "id": dashboard_id, "orgID": ORG, "name": name,
            "cells": [{"id": "c%d" % i} for i in range(cells)]}
        if stack:
            resources = [{"kind": "Dashboard", "resourceID": dashboard_id,
                          "templateMetaName": meta}] + list(extra)
            self.stacks.append({"id": stack, "orgID": ORG, "events": [
                {"eventType": "create", "resources": resources}]})

    def named(self, name):
        return [d for d in self.dashboards.values() if d["name"] == name]

    def requests(self, method, path=None):
        return [c for c in self.calls if c["method"] == method
                and (path is None or c["path"] == path)]

    def applies(self, dry_run=None):
        return [c["body"] for c in self.requests("POST", "/api/v2/templates/apply")
                if dry_run is None or c["body"]["dryRun"] is dry_run]

    def __call__(self, method, url, headers, data):
        if self.broken is not None:
            raise self.broken
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        body = json.loads(data) if data else None
        self.calls.append({"method": method, "url": url, "path": parts.path,
                           "query": query, "body": body, "headers": headers})
        failure = self.fail.get((method, parts.path))
        if failure:
            status, text = failure
            return status, text.encode()
        status, reply = self._route(method, parts.path, query, body)
        return status, b"" if reply is None else json.dumps(reply).encode()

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
            return 200, {"dashboards": listed}
        if (method, path) == ("GET", "/api/v2/stacks"):
            assert query == {"orgID": ORG}
            return 200, {"stacks": self.stacks}
        if path.startswith("/api/v2/dashboards/"):
            dashboard_id = path.rsplit("/", 1)[1]
            if dashboard_id not in self.dashboards:
                return 404, {"code": "not found", "message": "dashboard not found"}
            if method == "GET":
                return 200, self.dashboards[dashboard_id]
            if method == "DELETE":
                del self.dashboards[dashboard_id]
                return 204, None
        if (method, path) == ("POST", "/api/v2/templates/export"):
            assert body["orgIDs"] == [{"orgID": ORG}]
            (clause,) = body["resourceClauses"]
            dashboard = self.dashboards[clause["resourceID"]]
            return 200, [{"apiVersion": "influxdata.com/v2alpha1",
                          "kind": "Dashboard",
                          "metadata": {"name": "exported"},
                          "spec": {"name": dashboard["name"]}}]
        if (method, path) == ("POST", "/api/v2/templates/apply"):
            return self._apply(body)
        raise AssertionError("unexpected request %s %s" % (method, path))

    def _apply(self, body):
        assert body["orgID"] == ORG
        (item,) = body["template"]["contents"]
        stack_id = body.get("stackID")
        held = None
        if stack_id:
            (stack,) = [s for s in self.stacks if s["id"] == stack_id]
            held = stack["events"][-1]["resources"][0]["resourceID"]
            diff = {"dashboards": [{"kind": "Dashboard", "id": held,
                                    "stateStatus": "exists"}]}
        else:
            diff = {"dashboards": [{"kind": "Dashboard", "id": "0",
                                    "stateStatus": "new"}]}
        if self.dry_run_diff is not None:
            diff = self.dry_run_diff
        if body["dryRun"]:
            return 200, {"diff": diff, "summary": {}}
        charts = len(item["spec"]["charts"])
        if held:
            self.dashboards[held]["cells"] = [{"id": "c%d" % i}
                                              for i in range(charts)]
            return 201, {"stackID": stack_id, "diff": diff, "summary": {}}
        made = "made%d" % next(self._ids)
        stack_id = "stack-%s" % made
        cells = charts if self.copy_cells is None else self.copy_cells
        self.add(made, item["spec"]["name"], cells, stack_id,
                 item["metadata"]["name"])
        return 201, {"stackID": stack_id, "diff": diff, "summary": {}}


def _run(fake, *argv):
    return deploy.main(list(argv), environ=ENV, transport=fake)


# -- updating in place ---------------------------------------------------------

def test_a_dashboard_in_its_stack_is_updated_in_place(tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), cells=2, stack="s1",
             meta=_meta("pi-health"))
    backups = tmp_path / "backups"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0

    assert [b["dryRun"] for b in fake.applies()] == [True, False]
    assert {b.get("stackID") for b in fake.applies()} == {"s1"}
    assert set(fake.dashboards) == {"d1"}
    assert len(fake.dashboards["d1"]["cells"]) == _charts("pi-health")
    assert fake.requests("DELETE") == []
    out = capsys.readouterr().out
    assert "pi-health: updated dashboard d1 in place" in out


def test_the_live_dashboard_is_backed_up_before_it_changes(tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    backups = tmp_path / "backups"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0

    order = [(c["path"], (c["body"] or {}).get("dryRun")) for c in fake.calls]
    export = order.index(("/api/v2/templates/export", None))
    real = order.index(("/api/v2/templates/apply", False))
    assert export < real
    (backup,) = backups.iterdir()
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert json.loads(backup.read_text())[0]["spec"]["name"] == _name("pi-health")


def test_a_backup_never_overwrites_an_earlier_one(tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    backups = tmp_path / "backups"

    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0
    assert _run(fake, "--backup-dir", str(backups), "pi-health") == 0

    assert len(list(backups.iterdir())) == 2


def test_with_no_backup_dir_the_backups_go_in_a_directory_of_their_own(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(deploy.tempfile, "tempdir", str(tmp_path))
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))

    assert _run(fake, "pi-health") == 0

    (made,) = tmp_path.iterdir()
    assert stat.S_IMODE(made.stat().st_mode) == 0o700
    assert len(list(made.iterdir())) == 1
    assert "backups go in %s" % made in capsys.readouterr().out


def test_an_export_that_does_not_hold_the_dashboard_changes_nothing(tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    fake.fail[("POST", "/api/v2/templates/export")] = (200, "[]")

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies(dry_run=False) == []


# -- replacing a dashboard in no stack ----------------------------------------

def test_a_dashboard_in_no_stack_is_replaced_by_a_copy_in_a_stack_of_its_own(
        tmp_path, capsys):
    fake = FakeCloud()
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
        "/api/v2/dashboards/d1")
    assert paths.index("/api/v2/dashboards/" + copy["id"]) < paths.index(
        "/api/v2/dashboards/d1")
    assert "garage-sok: replaced dashboard d1 with %s" % copy["id"] in (
        capsys.readouterr().out)


def test_a_copy_that_lacks_cells_leaves_the_old_dashboard_in_place(
        tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("garage-sok"), cells=3)
    fake.copy_cells = _charts("garage-sok") - 1

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert "d1" in fake.dashboards
    assert fake.requests("DELETE") == []
    assert "kept dashboard d1" in capsys.readouterr().out


def test_a_failed_delete_is_reported(tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("garage-sok"))
    fake.fail[("DELETE", "/api/v2/dashboards/d1")] = (
        403, json.dumps({"code": "forbidden", "message": "write:dashboards denied"}))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    out = capsys.readouterr().out
    assert "cannot delete dashboard d1" in out
    assert "HTTP 403: write:dashboards denied" in out


# -- skipping -----------------------------------------------------------------

def test_two_live_copies_are_skipped_untouched(tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"))
    fake.add("d2", _name("pi-health"))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert fake.requests("POST", "/api/v2/templates/export") == []
    assert set(fake.dashboards) == {"d1", "d2"}
    assert "pi-health: skipped: Cloud has 2 dashboards named" in (
        capsys.readouterr().out)


def test_a_dashboard_missing_from_cloud_is_skipped(tmp_path, capsys):
    fake = FakeCloud()

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    assert "import it once by hand" in capsys.readouterr().out


def test_a_stack_that_knows_the_dashboard_by_another_meta_name_is_skipped(
        tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta="some-other-name")

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []
    out = capsys.readouterr().out
    assert "skipped: stack s1 knows dashboard d1 as 'some-other-name'" in out


def test_a_stack_that_holds_more_than_the_dashboard_is_skipped(tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"),
             extra=[{"kind": "Bucket", "resourceID": "b1",
                     "templateMetaName": "raw"}])

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []


def test_a_dashboard_in_two_stacks_is_skipped(tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    fake.stacks.append({"id": "s2", "events": [{"resources": [
        {"kind": "Dashboard", "resourceID": "d1",
         "templateMetaName": _meta("pi-health")}]}]})

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert fake.applies() == []


EXISTS = {"kind": "Dashboard", "id": "d1", "stateStatus": "exists"}


@pytest.mark.parametrize("diff", [
    {"dashboards": []},
    {"dashboards": [{"kind": "Dashboard", "id": "0", "stateStatus": "new"}]},
    {"dashboards": [EXISTS, {"kind": "Dashboard", "id": "d9",
                             "stateStatus": "remove"}]},
    {"dashboards": [dict(EXISTS, id="d9")]},
    {"dashboards": [EXISTS], "buckets": [{"stateStatus": "remove"}]},
    {},
])
def test_an_update_stops_unless_the_dry_run_shows_one_existing_dashboard(
        tmp_path, diff, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    fake.dry_run_diff = diff

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert len(fake.applies(dry_run=True)) == 1
    assert fake.applies(dry_run=False) == []
    assert fake.requests("POST", "/api/v2/templates/export") == []
    assert fake.requests("DELETE") == []
    assert "pi-health: skipped: the dry run" in capsys.readouterr().out


def test_a_replacement_stops_unless_the_dry_run_shows_one_dashboard_of_its_own(
        tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("garage-sok"))
    fake.dry_run_diff = {"dashboards": [EXISTS]}

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "garage-sok") == 1

    assert fake.applies(dry_run=False) == []
    assert fake.requests("DELETE") == []


# -- a dry run ------------------------------------------------------------------

def test_a_dry_run_changes_nothing(tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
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
    out = capsys.readouterr().out
    assert "pi-health: would update dashboard d1 in place, in stack s1" in out
    assert "garage-sok: would replace dashboard d2" in out


# -- errors and the token --------------------------------------------------------

def _all_output(capsys):
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_an_apply_error_is_reported_plainly(tmp_path, capsys):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    fake.fail[("POST", "/api/v2/templates/apply")] = (500, json.dumps(
        {"code": "internal error",
         "message": "failed to apply: read:orgs/%s is unauthorized" % ORG}))

    assert _run(fake, "--backup-dir", str(tmp_path / "b"), "pi-health") == 1

    assert "HTTP 500: failed to apply: read:orgs/%s is unauthorized" % ORG in (
        capsys.readouterr().out)


def test_the_token_goes_only_in_the_authorization_header(tmp_path):
    fake = FakeCloud()
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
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
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    fake.fail[("POST", "/api/v2/templates/apply")] = (
        401, json.dumps({"code": "unauthorized",
                         "message": "token %s is unauthorized" % TOKEN}))


def _breaks_the_connection_with_the_token_in_the_text(fake):
    fake.broken = OSError("connection reset while sending %s" % TOKEN)


def _succeeds(fake):
    fake.add("d1", _name("pi-health"), stack="s1", meta=_meta("pi-health"))
    fake.add("d2", _name("garage-sok"))


def _rejects_the_org_lookup_with_the_token_in_the_text(fake):
    fake.fail[("GET", "/api/v2/buckets")] = (403, "bad token " + TOKEN)


@pytest.mark.parametrize("setup", [
    _succeeds, _echoes_the_token_in_an_error,
    _breaks_the_connection_with_the_token_in_the_text,
    _rejects_the_org_lookup_with_the_token_in_the_text])
@pytest.mark.parametrize("dry_run", [False, True])
def test_the_token_never_appears_in_any_output(tmp_path, capsys, setup,
                                               dry_run):
    fake = FakeCloud()
    setup(fake)
    argv = ["--backup-dir", str(tmp_path / "b"), "pi-health", "garage-sok"]
    if dry_run:
        argv.insert(0, "--dry-run")

    deploy.main(argv, environ=ENV, transport=fake)

    out = _all_output(capsys)
    assert out.strip()
    assert TOKEN not in out


def test_a_token_given_as_a_name_is_not_echoed(capsys):
    fake = FakeCloud()

    assert _run(fake, TOKEN) == 2

    assert TOKEN not in _all_output(capsys)
    assert fake.calls == []


def test_without_credentials_in_the_environment_nothing_is_sent(capsys):
    fake = FakeCloud()

    assert deploy.main(["pi-health"], environ={}, transport=fake) == 2

    assert fake.calls == []
    assert "INFLUX_WRITE_TOKEN" in capsys.readouterr().err


def test_a_host_without_https_is_refused_before_the_token_is_sent(capsys):
    fake = FakeCloud()
    environ = dict(ENV, INFLUX_HOST="http://cloud.example")

    assert deploy.main(["pi-health"], environ=environ, transport=fake) == 2

    assert fake.calls == []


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
        name, capsys):
    fake = FakeCloud()

    assert _run(fake, name) == 2

    assert fake.calls == []
    assert "is not a built dashboard" in capsys.readouterr().err


def test_a_full_deploy_never_applies_a_dashboard_kept_in_cloud(tmp_path):
    fake = FakeCloud()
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
    exported = {c["body"]["resourceClauses"][0]["resourceID"]
                for c in fake.requests("POST", "/api/v2/templates/export")}
    assert not any(e.startswith("cloud") for e in exported)
    assert all(d in fake.dashboards for d in ("cloud%d" % n
                                              for n in range(len(kept))))


def test_a_built_dashboard_named_like_one_kept_in_cloud_is_skipped():
    template = deploy.Template("x", [], "x", "Load controller", 1)
    live = [{"id": "d1", "name": "Load controller"}]

    plan = deploy.decide(template, live, [], protected={"Load controller"})

    assert plan.action == deploy.SKIP
    assert "kept in Cloud" in plan.reason


# -- reading Cloud -------------------------------------------------------------------

def test_the_dashboard_list_is_read_page_by_page():
    fake = FakeCloud()
    for n in range(230):
        fake.add("d%03d" % n, "dashboard %d" % n)
    cloud = deploy.Cloud("https://cloud.example", TOKEN, fake)

    listed = cloud.dashboards(ORG)

    assert len(listed) == 230
    assert [c["query"].get("offset") for c in fake.requests("GET")] == [
        None, "100", "200"]


def test_a_list_that_ignores_the_offset_ends_the_paging():
    fake = FakeCloud()
    for n in range(100):
        fake.add("d%03d" % n, "dashboard %d" % n)
    pages = []

    def same_page_every_time(method, url, headers, data):
        pages.append(url)
        return fake("GET", url.split("&offset")[0], headers, data)

    listed = deploy.Cloud("https://cloud.example", TOKEN,
                          same_page_every_time).dashboards(ORG)

    assert len(listed) == 100
    assert len(pages) == 2


def test_a_redirect_is_not_followed():
    handler = deploy._RefuseRedirect()

    assert handler.redirect_request(None, None, 302, "Found", {},
                                    "https://elsewhere.example/") is None

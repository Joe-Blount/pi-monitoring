#!/usr/bin/env python3
"""Deploy the built dashboards to InfluxDB Cloud.

    python3 docs/dashboards/deploy.py [--dry-run] [--backup-dir DIR] [name ...]

With no names it deploys every dashboard file that build.py writes into this
directory. A name is a file's name, with or without ".json", such as
pi-health. The dashboards in cloud/ are made and changed in Cloud. This
never deploys them, and it skips a built dashboard that has the name of one
of them.

It reads INFLUX_HOST and INFLUX_WRITE_TOKEN from the environment, and no
file. The token goes only into the Authorization header of each request. It
is never printed.

A dashboard that belongs to a stack is updated in place, so its address
stays the same. A dashboard in no stack is replaced: the template goes in as
a second dashboard, in a stack of its own, and the first is deleted once the
second holds every cell. Either way Cloud's own dry run must show the one
expected change and nothing else, and the live dashboard is exported to the
backup directory before anything changes.

With --dry-run it reads, runs Cloud's dry run, and changes nothing.

Each dashboard gets one line that says what was done, or why not. The exit
status is 1 when any dashboard was skipped or failed.
"""

import argparse
import dataclasses
import itertools
import json
import os
import pathlib
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
CLOUD = HERE / "cloud"

#: Every built dashboard reads this bucket, so the organization that holds
#: it is the one the dashboards belong in. A bucket carries its
#: organization's id, which saves a lookup of the organization itself.
ORG_BUCKET = "raw"

#: The most dashboards one list request may ask for. Cloud refuses more.
PAGE = 100

#: Seconds to wait for one reply.
TIMEOUT = 60

UPDATE = "update"
REPLACE = "replace"
SKIP = "skip"


class DeployError(Exception):
    """A step that did not work. Its text never holds the token."""


def redact(text, secret):
    """The text with every copy of the secret masked."""
    if secret:
        text = text.replace(secret, "<token>")
    return text


# -- HTTP -------------------------------------------------------------------

class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error. urllib sends a request's headers on to
    wherever a redirect points, and the Authorization header is one of
    them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_transport(method, url, headers, data):
    """Make one request. Returns the status and the body as bytes. An error
    status is returned, not raised."""
    opener = urllib.request.build_opener(_RefuseRedirect)
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _error_text(raw):
    """The useful part of an error reply, short enough for one line."""
    text = (raw or b"").decode("utf-8", "replace")
    try:
        reply = json.loads(text)
    except ValueError:
        reply = None
    if isinstance(reply, dict) and reply.get("message"):
        text = str(reply["message"])
    text = " ".join(text.split())
    return text[:300] or "no message"


def _dict(value):
    return value if isinstance(value, dict) else {}


def _quote(value):
    return urllib.parse.quote(str(value), safe="")


class Cloud:
    """The InfluxDB Cloud requests a deploy makes. The transport is a
    function (method, url, headers, data) -> (status, body), which a test
    replaces."""

    def __init__(self, host, token, transport=urllib_transport):
        self._host = host.rstrip("/")
        self._token = token
        self._transport = transport

    def call(self, method, path, query=None, body=None):
        url = self._host + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": "Token " + self._token,
                   "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        where = "%s %s" % (method, path)
        try:
            status, raw = self._transport(method, url, headers, data)
        except Exception as exc:
            raise DeployError(redact("%s: %s" % (where, exc), self._token))
        if not 200 <= status < 300:
            raise DeployError(redact("%s: HTTP %d: %s"
                                     % (where, status, _error_text(raw)),
                                     self._token))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise DeployError("%s: the reply is not JSON" % where)

    def org_id(self):
        reply = _dict(self.call("GET", "/api/v2/buckets", {"name": ORG_BUCKET}))
        ids = {_dict(bucket).get("orgID") for bucket in reply.get("buckets") or []}
        ids.discard(None)
        if len(ids) != 1:
            raise DeployError(
                "the token sees %d organizations with a bucket named %s, "
                "not one" % (len(ids), ORG_BUCKET))
        return ids.pop()

    def dashboards(self, org_id):
        """Every dashboard in the organization, page by page."""
        found = {}
        query = {"orgID": org_id, "limit": PAGE}
        offset = 0
        while True:
            reply = _dict(self.call("GET", "/api/v2/dashboards", query))
            page = [_dict(item) for item in reply.get("dashboards") or []]
            fresh = [item for item in page if item.get("id") not in found]
            for item in fresh:
                found[item.get("id")] = item
            if len(page) < PAGE or not fresh:
                return list(found.values())
            offset += PAGE
            query = {"orgID": org_id, "limit": PAGE, "offset": offset}

    def dashboard(self, dashboard_id):
        return _dict(self.call("GET", "/api/v2/dashboards/" + _quote(dashboard_id)))

    def stacks(self, org_id):
        reply = _dict(self.call("GET", "/api/v2/stacks", {"orgID": org_id}))
        return [_dict(stack) for stack in reply.get("stacks") or []]

    def apply(self, org_id, contents, dry_run, stack_id=None):
        body = {"dryRun": dry_run, "orgID": org_id,
                "template": {"contents": contents}}
        if stack_id is not None:
            body["stackID"] = stack_id
        return _dict(self.call("POST", "/api/v2/templates/apply", body=body))

    def export(self, org_id, dashboard_id):
        body = {"orgIDs": [{"orgID": org_id}],
                "resourceClauses": [{"kind": "Dashboard",
                                     "resourceID": dashboard_id}]}
        return self.call("POST", "/api/v2/templates/export", body=body)

    def delete_dashboard(self, dashboard_id):
        self.call("DELETE", "/api/v2/dashboards/" + _quote(dashboard_id))


# -- what to deploy ---------------------------------------------------------

def built_files(directory=HERE):
    """The dashboard files build.py writes: the templates in this directory
    itself. The ones kept in Cloud sit in cloud/, a level down, so they are
    never among them."""
    return sorted(directory.glob("*.json"))


def select(names, directory=HERE):
    """The files to deploy: every built one, or the ones named."""
    built = {path.stem: path for path in built_files(directory)}
    if not names:
        return list(built.values())
    chosen = []
    for name in names:
        stem = name[:-len(".json")] if name.endswith(".json") else name
        if stem not in built:
            raise DeployError("%s is not a built dashboard. The built ones are: %s"
                              % (name, ", ".join(sorted(built))))
        if built[stem] not in chosen:
            chosen.append(built[stem])
    return chosen


def cloud_names(directory=CLOUD):
    """The names of the dashboards kept in Cloud, from their exports."""
    names = set()
    for path in sorted(directory.glob("*.json")):
        try:
            contents = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise DeployError("cannot read %s: %s" % (path, exc))
        for item in contents if isinstance(contents, list) else []:
            name = _dict(_dict(item).get("spec")).get("name")
            if isinstance(name, str):
                names.add(name)
    return names


@dataclasses.dataclass
class Template:
    stem: str
    contents: list
    meta_name: str
    name: str
    charts: int


def load_template(path):
    """The one dashboard a built file holds."""
    try:
        contents = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise DeployError("cannot read %s: %s" % (path.name, exc))
    if not (isinstance(contents, list) and len(contents) == 1):
        raise DeployError("%s does not hold exactly one template object"
                          % path.name)
    item = _dict(contents[0])
    meta_name = _dict(item.get("metadata")).get("name")
    spec = _dict(item.get("spec"))
    name = spec.get("name")
    charts = spec.get("charts")
    if (item.get("kind") != "Dashboard"
            or not isinstance(meta_name, str) or not meta_name
            or not isinstance(name, str) or not name
            or not isinstance(charts, list)):
        raise DeployError("%s is not a dashboard template with a "
                          "metadata.name, a spec.name and spec.charts"
                          % path.name)
    return Template(path.stem, contents, meta_name, name, len(charts))


# -- what to do with each one -----------------------------------------------

@dataclasses.dataclass
class Plan:
    action: str
    reason: str = ""
    dashboard_id: str = ""
    stack_id: str = ""


def last_resources(stack):
    """The resources a stack holds, from its latest event."""
    events = _dict(stack).get("events") or []
    if not events:
        return []
    return [_dict(item) for item in _dict(events[-1]).get("resources") or []]


def stacks_holding(stacks, dashboard_id):
    """Each stack that holds the dashboard, with its entry for it."""
    held = []
    for stack in stacks:
        for resource in last_resources(stack):
            if (resource.get("kind") == "Dashboard"
                    and resource.get("resourceID") == dashboard_id):
                held.append((stack, resource))
    return held


def decide(template, live, stacks, protected=()):
    """Update in place, replace, or skip, and why."""
    if template.name in protected:
        return Plan(SKIP, "a dashboard kept in Cloud has the name %r"
                    % template.name)
    copies = [item for item in live if item.get("name") == template.name]
    if not copies:
        return Plan(SKIP, "Cloud has no dashboard named %r; import it once "
                    "by hand" % template.name)
    if len(copies) > 1:
        return Plan(SKIP, "Cloud has %d dashboards named %r; delete all but "
                    "one" % (len(copies), template.name))
    dashboard_id = copies[0].get("id")
    if not dashboard_id:
        return Plan(SKIP, "Cloud lists the dashboard with no id")
    held = stacks_holding(stacks, dashboard_id)
    if not held:
        return Plan(REPLACE, dashboard_id=dashboard_id)
    if len(held) > 1:
        return Plan(SKIP, "dashboard %s is in %d stacks"
                    % (dashboard_id, len(held)), dashboard_id)
    stack, resource = held[0]
    stack_id = stack.get("id")
    if not stack_id:
        return Plan(SKIP, "Cloud lists the stack of dashboard %s with no id"
                    % dashboard_id, dashboard_id)
    if resource.get("templateMetaName") != template.meta_name:
        return Plan(SKIP, "stack %s knows dashboard %s as %r, the file as %r"
                    % (stack_id, dashboard_id,
                       resource.get("templateMetaName"), template.meta_name),
                    dashboard_id, stack_id)
    if len(last_resources(stack)) != 1:
        return Plan(SKIP, "stack %s holds more than dashboard %s"
                    % (stack_id, dashboard_id), dashboard_id, stack_id)
    return Plan(UPDATE, dashboard_id=dashboard_id, stack_id=stack_id)


def dry_run_problem(plan, reply):
    """Why Cloud's dry run does not show the one change the plan expects,
    or None when it does. In place, the one dashboard exists; as a
    replacement, it is a dashboard of its own."""
    diff = _dict(_dict(reply).get("diff"))
    others = sorted(kind for kind, entries in diff.items()
                    if kind != "dashboards" and entries)
    if others:
        return "the dry run also changes %s" % ", ".join(others)
    dashboards = diff.get("dashboards") or []
    if len(dashboards) != 1:
        return "the dry run shows %d dashboards, not one" % len(dashboards)
    entry = _dict(dashboards[0])
    expected = "exists" if plan.action == UPDATE else "new"
    if entry.get("stateStatus") != expected:
        return ("the dry run shows the dashboard as %r, not %r"
                % (entry.get("stateStatus"), expected))
    if plan.action == UPDATE and entry.get("id") not in (None, plan.dashboard_id):
        return ("the dry run changes dashboard %s, not %s"
                % (entry.get("id"), plan.dashboard_id))
    return None


# -- carrying it out ----------------------------------------------------------

class Backups:
    """Where each live dashboard's export goes before it changes. The
    directory is made on first use, and only the owner can read a file in
    it."""

    def __init__(self, directory, say):
        self._directory = directory
        self._say = say
        self._ready = False

    def write(self, stem, dashboard_id, exported):
        if not self._ready:
            if self._directory is None:
                self._directory = tempfile.mkdtemp(prefix="dashboard-backups-")
            else:
                os.makedirs(self._directory, mode=0o700, exist_ok=True)
            self._ready = True
            self._say("backups go in %s" % self._directory)
        text = json.dumps(exported, indent=2) + "\n"
        base = "%s-%s" % (stem, "".join(c for c in str(dashboard_id)
                                         if c.isalnum()))
        for n in itertools.count():
            name = base + (".json" if n == 0 else "-%d.json" % n)
            path = os.path.join(self._directory, name)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "w") as handle:
                handle.write(text)
            return name


def _back_up(cloud, org_id, template, plan, backups):
    exported = cloud.export(org_id, plan.dashboard_id)
    items = exported if isinstance(exported, list) else []
    if not any(_dict(item).get("kind") == "Dashboard"
               and _dict(_dict(item).get("spec")).get("name") == template.name
               for item in items):
        raise DeployError("the export of dashboard %s does not hold it"
                          % plan.dashboard_id)
    return backups.write(template.stem, plan.dashboard_id, exported)


def _cells(cloud, dashboard_id):
    return len(cloud.dashboard(dashboard_id).get("cells") or [])


def _update(cloud, org_id, template, plan, backup):
    try:
        cloud.apply(org_id, template.contents, dry_run=False,
                    stack_id=plan.stack_id)
        cells = _cells(cloud, plan.dashboard_id)
    except DeployError as exc:
        return False, ("failed to update dashboard %s: %s; backup %s"
                       % (plan.dashboard_id, exc, backup))
    if cells != template.charts:
        return False, ("dashboard %s holds %d cells after the update, not %d; "
                       "backup %s" % (plan.dashboard_id, cells,
                                      template.charts, backup))
    return True, ("updated dashboard %s in place; backup %s"
                  % (plan.dashboard_id, backup))


def _replace(cloud, org_id, template, plan, backup):
    old = plan.dashboard_id
    try:
        cloud.apply(org_id, template.contents, dry_run=False)
    except DeployError as exc:
        return False, "failed to apply: %s; kept dashboard %s" % (exc, old)
    try:
        copies = [item.get("id") for item in cloud.dashboards(org_id)
                  if item.get("name") == template.name
                  and item.get("id") != old]
        if len(copies) != 1:
            return False, ("Cloud holds %d copies besides dashboard %s after "
                           "the apply, not one; kept it" % (len(copies), old))
        (replacement,) = copies
        cells = _cells(cloud, replacement)
    except DeployError as exc:
        return False, ("applied, but cannot check the copy: %s; kept "
                       "dashboard %s" % (exc, old))
    if cells != template.charts:
        return False, ("the copy %s holds %d cells, not %d; kept dashboard %s"
                       % (replacement, cells, template.charts, old))
    try:
        cloud.delete_dashboard(old)
    except DeployError as exc:
        return False, ("made dashboard %s, but cannot delete dashboard %s: %s"
                       % (replacement, old, exc))
    return True, ("replaced dashboard %s with %s, in a stack of its own; "
                  "backup %s" % (old, replacement, backup))


def deploy(cloud, org_id, template, plan, dry_run, backups):
    """Carry out the plan for one dashboard. Returns whether it went as it
    should, and the line that says what happened."""
    if plan.action == SKIP:
        return False, "skipped: " + plan.reason
    stack_id = plan.stack_id if plan.action == UPDATE else None
    try:
        reply = cloud.apply(org_id, template.contents, dry_run=True,
                            stack_id=stack_id)
    except DeployError as exc:
        return False, "failed in the dry run: %s" % exc
    problem = dry_run_problem(plan, reply)
    if problem:
        return False, "skipped: " + problem
    if dry_run:
        if plan.action == UPDATE:
            return True, ("would update dashboard %s in place, in stack %s"
                          % (plan.dashboard_id, plan.stack_id))
        return True, ("would replace dashboard %s with a copy in a stack of "
                      "its own" % plan.dashboard_id)
    try:
        backup = _back_up(cloud, org_id, template, plan, backups)
    except (DeployError, OSError) as exc:
        return False, ("failed to back up dashboard %s, so changed nothing: %s"
                       % (plan.dashboard_id, exc))
    if plan.action == UPDATE:
        return _update(cloud, org_id, template, plan, backup)
    return _replace(cloud, org_id, template, plan, backup)


def _parser():
    parser = argparse.ArgumentParser(
        description="Deploy the built dashboards to InfluxDB Cloud.",
        epilog="Reads INFLUX_HOST and INFLUX_WRITE_TOKEN from the "
               "environment.")
    parser.add_argument("--dry-run", action="store_true",
                        help="read and run Cloud's dry run only; change "
                             "nothing")
    parser.add_argument("--backup-dir",
                        help="where to export each live dashboard before it "
                             "changes (default: a directory made under the "
                             "system's temporary directory)")
    parser.add_argument("names", nargs="*",
                        help="dashboards to deploy, by file name, such as "
                             "pi-health (default: every built one)")
    return parser


def main(argv=None, environ=None, transport=urllib_transport):
    args = _parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    host = environ.get("INFLUX_HOST", "").strip()
    token = environ.get("INFLUX_WRITE_TOKEN", "").strip()

    def say(text, stream=None):
        print(redact(text, token), file=stream or sys.stdout)

    try:
        paths = select(args.names)
        protected = cloud_names()
    except DeployError as exc:
        say(str(exc), sys.stderr)
        return 2
    if not host or not token:
        say("set INFLUX_HOST and INFLUX_WRITE_TOKEN in the environment",
            sys.stderr)
        return 2
    if not host.startswith("https://"):
        say("INFLUX_HOST must start with https://, so that the token goes "
            "out encrypted", sys.stderr)
        return 2

    cloud = Cloud(host, token, transport)
    try:
        org_id = cloud.org_id()
        live = cloud.dashboards(org_id)
        stacks = cloud.stacks(org_id)
    except DeployError as exc:
        say("cannot read Cloud: %s" % exc, sys.stderr)
        return 1

    backups = None if args.dry_run else Backups(args.backup_dir, say)
    all_ok = True
    for path in paths:
        try:
            template = load_template(path)
        except DeployError as exc:
            ok, line = False, "failed: %s" % exc
        else:
            plan = decide(template, live, stacks, protected)
            ok, line = deploy(cloud, org_id, template, plan, args.dry_run,
                              backups)
        say("%s: %s" % (path.stem, line))
        all_ok = all_ok and ok
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())

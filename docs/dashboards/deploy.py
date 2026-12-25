#!/usr/bin/env python3
"""Deploy the built dashboards to InfluxDB Cloud.

    python3 docs/dashboards/deploy.py [--dry-run] [--backup-dir DIR] [name ...]

With no names it deploys every dashboard file that build.py writes into this
directory. A name is a file's name, with or without ".json", such as
pi-health. The dashboards in cloud/ are made and changed in Cloud. This
never deploys them. It also skips a built dashboard that has the same name
as a dashboard in cloud/.

It reads INFLUX_HOST and INFLUX_WRITE_TOKEN from the environment, and no
file. The token goes only into the Authorization header of each request. It
is never printed.

A dashboard that belongs to a stack is updated in place, so its address
stays the same. A dashboard in no stack is replaced: the template goes in as
a second dashboard, in a stack of its own, and the first is deleted once the
second holds every cell. Either way Cloud's own dry run must show the one
expected change and nothing else, and the live dashboard is exported to the
backup directory before anything changes. The export must hold that one
dashboard, and beside it only the labels the dashboard names, or nothing
changes.

When the reply to a replacement names no one dashboard, the copy is found
in the dashboard list instead. That is safe: the copy must be the only other
dashboard with the name, and it must hold every cell, before the first is
deleted.

The backups go in the directory --backup-dir names. Without it they go in a
directory under the system's temporary directory, which a reboot can clear.

With --dry-run it reads, runs Cloud's dry run, and changes nothing.

Each dashboard gets one line that says what was done, or why not. A line
that starts "applied, but" means the change is in Cloud and a check after it
failed. The exit status is 1 when any dashboard was skipped or failed, and 2
when the command line or the environment is wrong.
"""

import argparse
import dataclasses
import http.client
import itertools
import json
import os
import pathlib
import sys
import tempfile
import time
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

#: A read that Cloud answers with one of these is tried again, up to
#: ATTEMPTS times in all, after BACKOFF seconds and then twice that.
ATTEMPTS = 3
BACKOFF = 1.0

#: The longest piece of an error reply a line carries.
ERROR_TEXT = 300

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


def clean_token(token):
    """Whether the token is all printable characters, with no whitespace
    and no control character. A token read from a file with a stray
    carriage return or space would be refused by Cloud in a way that is
    hard to see."""
    return bool(token) and all(33 <= ord(c) <= 126 for c in token)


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


def _masked(value, secret):
    """A decoded JSON value with the secret masked in every string, keys
    included. Masking the decoded strings, before they are encoded again,
    catches a token that JSON would spell in escapes, such as one that
    holds a quote or a backslash."""
    if isinstance(value, str):
        return redact(value, secret)
    if isinstance(value, list):
        return [_masked(item, secret) for item in value]
    if isinstance(value, dict):
        return {redact(str(key), secret): _masked(item, secret)
                for key, item in value.items()}
    return value


def _one_line(text, secret):
    """Text masked, then put on one line and cut short. Masking first
    means a cut cannot leave part of the token behind."""
    text = " ".join(redact(text, secret).split())
    return text[:ERROR_TEXT] or "no message"


def json_text(value, secret):
    """A decoded JSON value as one masked line."""
    return _one_line(json.dumps(_masked(value, secret), ensure_ascii=False),
                     secret)


def _error_text(raw, secret):
    """The useful part of an error reply, masked and then cut short enough
    for one line: its message when it has one, else the whole reply. A
    reply that is JSON is decoded first, since JSON can spell the token in
    escapes that a mask of the raw text does not see."""
    text = (raw or b"").decode("utf-8", "replace")
    try:
        reply = json.loads(text)
    except ValueError:
        return _one_line(text, secret)
    message = _dict(reply).get("message")
    if isinstance(message, str) and message:
        return _one_line(message, secret)
    return json_text(reply, secret)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _quote(value):
    return urllib.parse.quote(str(value), safe="")


def _listed(reply, key, where):
    """The list a reply holds under the key. A reply without one is an
    error, so a change in what Cloud returns stops the deploy rather than
    reading as an empty organization."""
    items = _dict(reply).get(key)
    if not isinstance(items, list):
        raise DeployError("%s: the reply holds no %s list" % (where, key))
    return [_dict(item) for item in items]


class Cloud:
    """The InfluxDB Cloud requests a deploy makes. The transport is a
    function (method, url, headers, data) -> (status, body), which a test
    replaces, as it does the sleep between tries of a read."""

    def __init__(self, host, token, transport=urllib_transport,
                 sleep=time.sleep):
        self._host = host.rstrip("/")
        self._token = token
        self._transport = transport
        self._sleep = sleep

    @property
    def token(self):
        """The token, for masking it in text about a reply."""
        return self._token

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
        for attempt in range(ATTEMPTS):
            try:
                status, raw = self._transport(method, url, headers, data)
            except (OSError, http.client.HTTPException, ValueError) as exc:
                raise DeployError(redact("%s: %s" % (where, exc), self._token))
            busy = status == 429 or status >= 500
            if method != "GET" or not busy or attempt + 1 == ATTEMPTS:
                break
            self._sleep(BACKOFF * 2 ** attempt)
        if not 200 <= status < 300:
            raise DeployError("%s: HTTP %d: %s"
                              % (where, status, _error_text(raw, self._token)))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise DeployError("%s: the reply is not JSON" % where)

    def org_id(self):
        where = "GET /api/v2/buckets"
        reply = self.call("GET", "/api/v2/buckets", {"name": ORG_BUCKET})
        ids = [bucket.get("orgID") for bucket in _listed(reply, "buckets", where)]
        if not all(isinstance(value, str) and value for value in ids):
            raise DeployError("%s: a bucket named %s has no organization id"
                              % (where, ORG_BUCKET))
        ids = set(ids)
        if len(ids) != 1:
            raise DeployError(
                "the token sees %d organizations with a bucket named %s, "
                "not one" % (len(ids), ORG_BUCKET))
        return ids.pop()

    def dashboards(self, org_id):
        """Every dashboard in the organization, page by page."""
        where = "GET /api/v2/dashboards"
        found = {}
        query = {"orgID": org_id, "limit": PAGE}
        offset = 0
        while True:
            page = _listed(self.call("GET", "/api/v2/dashboards", query),
                           "dashboards", where)
            if not all(isinstance(item.get("id"), str) and item.get("id")
                       for item in page):
                raise DeployError("%s: the list holds a dashboard with no id"
                                  % where)
            fresh = [item for item in page if item.get("id") not in found]
            for item in fresh:
                found[item.get("id")] = item
            if len(page) < PAGE:
                return list(found.values())
            if not fresh:
                raise DeployError("%s: a full page at offset %d repeats "
                                  "dashboards already read, so the list "
                                  "cannot be read whole" % (where, offset))
            offset += PAGE
            query = {"orgID": org_id, "limit": PAGE, "offset": offset}

    def cells(self, dashboard_id):
        """How many cells a dashboard holds."""
        path = "/api/v2/dashboards/" + _quote(dashboard_id)
        return len(_listed(self.call("GET", path), "cells", "GET " + path))

    def stacks(self, org_id):
        where = "GET /api/v2/stacks"
        stacks = _listed(self.call("GET", "/api/v2/stacks", {"orgID": org_id}),
                         "stacks", where)
        for stack in stacks:
            problem = stack_problem(stack)
            if problem:
                raise DeployError("%s: stack %s %s"
                                  % (where, stack.get("id"), problem))
        return stacks

    def apply(self, org_id, contents, dry_run, stack_id=None):
        body = {"dryRun": dry_run, "orgID": org_id,
                "template": {"contents": contents}}
        if stack_id is not None:
            body["stackID"] = stack_id
        return _dict(self.call("POST", "/api/v2/templates/apply", body=body))

    def export(self, dashboard_id):
        """The template of one dashboard. Naming the organization as well
        would export all of it."""
        body = {"resources": [{"kind": "Dashboard", "id": dashboard_id}]}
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
    """The names of the dashboards kept in Cloud, from their exports. A
    file this cannot read stops the deploy, since a name missed here is a
    dashboard a deploy could overwrite."""
    if not directory.is_dir():
        raise DeployError("%s is missing, so the dashboards kept in Cloud "
                          "are not known" % directory)
    names = set()
    for path in sorted(directory.glob("*.json")):
        try:
            contents = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise DeployError("cannot read %s: %s" % (path, exc))
        if not isinstance(contents, list):
            raise DeployError("%s is not a template list" % path)
        found = [_dict(_dict(item).get("spec")).get("name")
                 for item in contents if _dict(item).get("kind") == "Dashboard"]
        if not found or not all(isinstance(name, str) and name
                                for name in found):
            raise DeployError("%s holds no dashboard with a spec.name" % path)
        names.update(found)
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


def stack_problem(stack):
    """Why a stack is not in the shape this reads, or None when it is. A
    stack holds a list of one or more events. An event may hold a list of
    resources, each an object. The event that makes a stack holds none, so
    an event with no resources, or with null for them, is in shape."""
    events = _dict(stack).get("events")
    if not isinstance(events, list) or not events:
        return "holds no events"
    for event in events:
        if not isinstance(event, dict):
            return "holds an event that is not an object"
        resources = event.get("resources")
        if resources is None:
            continue
        if not (isinstance(resources, list)
                and all(isinstance(item, dict) for item in resources)):
            return "holds an event whose resources are not a list of objects"
    return None


def last_resources(stack):
    """The resources a stack holds: those of its latest event that lists
    resources. Events run oldest first. An event with no resources list
    says nothing about them, so a stack with only such events holds none."""
    for event in reversed(_dict(stack).get("events") or []):
        resources = _dict(event).get("resources")
        if isinstance(resources, list):
            return [_dict(item) for item in resources]
    return []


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


def canonical_id(value):
    """An id as Cloud's listings spell it, sixteen hex digits. A template
    reply spells the same id as a decimal number, as text or as a JSON
    number. A decimal text is never sixteen digits long for an id Cloud
    makes."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return "%016x" % value
    if isinstance(value, str) and value.isdigit() and len(value) != 16:
        return "%016x" % int(value)
    return value.lower() if isinstance(value, str) else value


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
    if (plan.action == UPDATE and canonical_id(entry.get("id"))
            != canonical_id(plan.dashboard_id)):
        return ("the dry run changes dashboard %s, not %s"
                % (entry.get("id"), plan.dashboard_id))
    return None


def reply_ids(reply):
    """The dashboard ids an apply reply names, in its summary or its diff.
    An id of zeros stands for a dashboard that does not exist, so it is
    left out."""
    ids = set()
    for part in ("summary", "diff"):
        entries = _dict(_dict(reply).get(part)).get("dashboards")
        for entry in entries if isinstance(entries, list) else []:
            value = canonical_id(_dict(entry).get("id"))
            if isinstance(value, str) and value.strip("0"):
                ids.add(value)
    return ids


def made_by_apply(reply, old):
    """The id of the dashboard an apply made and the id of its stack, each
    None when the reply does not name it. Two different ids name no one
    dashboard."""
    ids = reply_ids(reply) - {canonical_id(old)}
    stack = _dict(reply).get("stackID")
    return (ids.pop() if len(ids) == 1 else None,
            stack if isinstance(stack, str) and stack.strip("0") else None)


def apply_problem(reply, secret, dashboard_id=None):
    """Why the reply to a real apply does not show a clean change, or None
    when it does. It must hold no errors and, for an update, name the
    dashboard it updated. The errors are masked before they are cut."""
    errors = _dict(reply).get("errors")
    if errors:
        return "the reply holds errors: %s" % json_text(errors, secret)
    if dashboard_id is not None and canonical_id(dashboard_id) not in reply_ids(reply):
        return "the reply does not name dashboard %s" % dashboard_id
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
                self._say("backups go in %s, under the temporary directory, "
                          "which a reboot can clear; name a directory with "
                          "--backup-dir to keep them" % self._directory)
            else:
                os.makedirs(self._directory, mode=0o700, exist_ok=True)
                self._say("backups go in %s" % self._directory)
            self._ready = True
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


def export_problem(exported, name, cells):
    """Why an export is not a backup of the one live dashboard, or None
    when it is. It must hold that dashboard, with one chart for each cell
    the live dashboard holds. Beside it, it may hold only the labels the
    dashboard's associations name, which an export carries with it."""
    if not isinstance(exported, list):
        return "the export is not a template list"
    items = [_dict(item) for item in exported]
    dashboards = [item for item in items if item.get("kind") == "Dashboard"]
    if len(dashboards) != 1:
        return "the export holds %d dashboards, not one" % len(dashboards)
    (dashboard,) = dashboards
    spec = _dict(dashboard.get("spec"))
    associations = spec.get("associations")
    named = set()
    for entry in associations if isinstance(associations, list) else []:
        if _dict(entry).get("kind") != "Label":
            continue
        label = _dict(entry).get("name")
        if not (isinstance(label, str) and label):
            return "the dashboard names a label by %r, not by a name" % (label,)
        named.add(label)
    for item in items:
        if item is dashboard:
            continue
        if item.get("kind") != "Label":
            return "the export holds a %s beside the dashboard" % (
                item.get("kind"),)
        label = _dict(item.get("metadata")).get("name")
        if not (isinstance(label, str) and label):
            return "the export holds a label with %r for a name" % (label,)
        if label not in named:
            return ("the export holds label %r, which the dashboard does not "
                    "name" % label)
    if spec.get("name") != name:
        return "the export holds dashboard %r, not %r" % (spec.get("name"), name)
    charts = spec.get("charts")
    if not isinstance(charts, list) or len(charts) != cells:
        return ("the export holds %s charts, but the live dashboard holds %d "
                "cells" % (len(charts) if isinstance(charts, list) else "no",
                           cells))
    return None


def _back_up(cloud, template, plan, backups):
    cells = cloud.cells(plan.dashboard_id)
    exported = cloud.export(plan.dashboard_id)
    problem = export_problem(exported, template.name, cells)
    if problem:
        raise DeployError(problem)
    return backups.write(template.stem, plan.dashboard_id, exported)


def _update(cloud, org_id, template, plan, backup):
    dashboard = plan.dashboard_id
    try:
        reply = cloud.apply(org_id, template.contents, dry_run=False,
                            stack_id=plan.stack_id)
    except DeployError as exc:
        return False, ("failed to apply, and the change may have landed: %s; "
                       "dashboard %s, stack %s; backup %s"
                       % (exc, dashboard, plan.stack_id, backup))
    problem = apply_problem(reply, cloud.token, dashboard)
    if problem:
        return False, ("applied, but %s; dashboard %s, stack %s; backup %s"
                       % (problem, dashboard, plan.stack_id, backup))
    try:
        cells = cloud.cells(dashboard)
    except DeployError as exc:
        return False, ("applied, but the check after it failed: %s; "
                       "dashboard %s, stack %s; backup %s"
                       % (exc, dashboard, plan.stack_id, backup))
    if cells != template.charts:
        return False, ("applied, but dashboard %s holds %d cells, not %d; "
                       "backup %s" % (dashboard, cells, template.charts,
                                      backup))
    return True, ("updated dashboard %s in place, in stack %s; backup %s"
                  % (dashboard, plan.stack_id, backup))


def _find_copy(cloud, org_id, name, old):
    copies = [item.get("id") for item in cloud.dashboards(org_id)
              if item.get("name") == name and item.get("id") != old]
    if len(copies) != 1:
        raise DeployError("Cloud lists %d copies besides dashboard %s, not "
                          "one" % (len(copies), old))
    return copies[0]


def _replace(cloud, org_id, template, plan, backup):
    old = plan.dashboard_id
    try:
        reply = cloud.apply(org_id, template.contents, dry_run=False)
    except DeployError as exc:
        return False, ("failed to apply, and the change may have landed: %s; "
                       "look for a copy beside dashboard %s, which is kept; "
                       "backup %s" % (exc, old, backup))
    copy, stack = made_by_apply(reply, old)

    def where(kept=True):
        return ("copy %s, stack %s; %s; backup %s"
                % (copy or "unknown", stack or "unknown",
                   "kept dashboard %s" % old if kept else
                   "the old dashboard %s may be gone" % old, backup))

    problem = apply_problem(reply, cloud.token)
    if problem:
        return False, "applied, but %s; %s" % (problem, where())
    try:
        if copy is None:
            copy = _find_copy(cloud, org_id, template.name, old)
        cells = cloud.cells(copy)
    except DeployError as exc:
        return False, "applied, but the check after it failed: %s; %s" % (
            exc, where())
    if cells != template.charts:
        return False, ("applied, but the copy holds %d cells, not %d; %s"
                       % (cells, template.charts, where()))
    try:
        cloud.delete_dashboard(old)
    except DeployError as exc:
        return False, ("applied, but deleting dashboard %s failed: %s; %s"
                       % (old, exc, where(kept=False)))
    return True, ("replaced dashboard %s with %s, in stack %s; backup %s"
                  % (old, copy, stack or "unknown", backup))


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
        backup = _back_up(cloud, template, plan, backups)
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
                             "system's temporary directory, which a reboot "
                             "can clear)")
    parser.add_argument("names", nargs="*",
                        help="dashboards to deploy, by file name, such as "
                             "pi-health (default: every built one)")
    return parser


def main(argv=None, environ=None, transport=urllib_transport,
         sleep=time.sleep, directory=HERE, cloud_directory=CLOUD):
    args = _parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    host = environ.get("INFLUX_HOST", "").strip()
    token = environ.get("INFLUX_WRITE_TOKEN", "")

    # These refusals print constant text, unmasked. Masking with a token
    # that fails these checks, such as a single space, would garble them.
    if not host or not token:
        print("set INFLUX_HOST and INFLUX_WRITE_TOKEN in the environment",
              file=sys.stderr)
        return 2
    if not clean_token(token):
        print("INFLUX_WRITE_TOKEN holds whitespace or a control character; "
              "write the token into its file again without them",
              file=sys.stderr)
        return 2
    if not host.startswith("https://"):
        print("INFLUX_HOST must start with https://, so that the token goes "
              "out encrypted", file=sys.stderr)
        return 2

    def say(text, stream=None):
        # Text from a reply can hold characters the terminal cannot show,
        # such as a lone surrogate. Those print as escapes and never raise,
        # so the line that names the backup is never lost.
        out = stream or sys.stdout
        encoding = getattr(out, "encoding", None) or "utf-8"
        line = redact(text, token).encode(encoding, "backslashreplace")
        print(line.decode(encoding, "replace"), file=out)

    try:
        paths = select(args.names, directory)
        protected = cloud_names(cloud_directory)
    except DeployError as exc:
        say(str(exc), sys.stderr)
        return 2
    if not paths:
        say("%s holds no built dashboard to deploy" % directory, sys.stderr)
        return 2

    cloud = Cloud(host, token, transport, sleep)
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

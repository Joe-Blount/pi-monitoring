"""The shapes of the InfluxDB Cloud replies a dashboard deploy reads.

Seen from Cloud itself:

- A dashboard export is a list of template objects, in the format of the
  files in docs/dashboards/cloud. An export that names the organization
  holds the whole organization: dashboards, buckets, variables and telegraf
  configurations.
- An apply with no stack answers HTTP 201 and carries a stackID.
- A dry run carries diff.dashboards, each entry with a stateStatus, which is
  "exists" for a dashboard the stack already holds.
- A stack's events run oldest first. The event that makes a stack holds no
  resources, and a later event holds what the stack was given.

Taken from the template service of the open source InfluxDB, and not seen
from Cloud:

- summary.dashboards[].id, the id of each dashboard after an apply.
- The id in a diff entry, which is all zeros for a dashboard that does not
  exist.
- The other keys of diff and summary, all empty lists for a template that
  holds one dashboard.
- An export that names one dashboard by its id and no organization holds
  that one dashboard only, with a Label object for each label on it, named
  in the dashboard's associations.
- Whether a stack event with no resources leaves the key out or holds null.
"""

ZERO_ID = "0000000000000000"

DIFF_KINDS = ("buckets", "checks", "labels", "labelMappings",
              "notificationEndpoints", "notificationRules", "tasks",
              "telegrafConfigs", "variables")

SUMMARY_KINDS = DIFF_KINDS + ("missingEnvs", "missingSecrets")


def dashboard_object(meta_name, name, charts, labels=()):
    """One dashboard as a template holds it. A label on it is named in its
    associations by the label's own metadata name."""
    spec = {"name": name, "description": "",
            "charts": [{"kind": "Markdown", "name": "Name this Cell",
                        "note": "cell %d" % n, "height": 1, "width": 1,
                        "xPos": 0, "yPos": n} for n in range(charts)]}
    if labels:
        spec["associations"] = [{"kind": "Label", "name": label}
                                for label in labels]
    return {"apiVersion": "influxdata.com/v2alpha1", "kind": "Dashboard",
            "metadata": {"name": meta_name}, "spec": spec}


def label_object(meta_name):
    """A label, as an export of a dashboard that carries it holds it."""
    return {"apiVersion": "influxdata.com/v2alpha1", "kind": "Label",
            "metadata": {"name": meta_name},
            "spec": {"name": meta_name, "color": "#326BBA"}}


def export_reply(meta_name, name, charts, labels=()):
    """An export of one dashboard, with the labels it carries."""
    return ([label_object(label) for label in labels]
            + [dashboard_object(meta_name, name, charts, labels)])


def org_wide_export(meta_name, name, charts):
    """An export of the whole organization, with the one dashboard in it."""
    return [
        {"apiVersion": "influxdata.com/v2alpha1", "kind": "Bucket",
         "metadata": {"name": "raw"}, "spec": {"name": "raw"}},
        {"apiVersion": "influxdata.com/v2alpha1", "kind": "Variable",
         "metadata": {"name": "pi"},
         "spec": {"name": "pi", "type": "query", "language": "flux",
                  "query": "import \"influxdata/influxdb/schema\""}},
        {"apiVersion": "influxdata.com/v2alpha1", "kind": "Telegraf",
         "metadata": {"name": "collector"},
         "spec": {"name": "collector", "config": ""}},
        dashboard_object(meta_name, name, charts),
        dashboard_object("another", "Another dashboard", 2),
    ]


def _diff_entry(dashboard_id, meta_name, name, state):
    entry = {"kind": "Dashboard", "id": dashboard_id, "stateStatus": state,
             "templateMetaName": meta_name,
             "new": {"name": name, "description": "", "charts": []}}
    if state == "exists":
        entry["old"] = {"name": name, "description": "", "charts": []}
    return entry


def apply_reply(meta_name, name, dashboard_id, state, stack_id=None,
                made_id=None, sources=()):
    """The reply to an apply. A dry run names no stack it would make and
    holds no made dashboard. A real apply names its stack and, in the
    summary, the id of the dashboard it made or updated."""
    diff = {kind: [] for kind in DIFF_KINDS}
    diff["dashboards"] = [_diff_entry(dashboard_id, meta_name, name, state)]
    summary = {kind: [] for kind in SUMMARY_KINDS}
    summary["dashboards"] = []
    if made_id is not None:
        summary["dashboards"] = [{
            "kind": "Dashboard", "templateMetaName": meta_name,
            "envReferences": [], "id": made_id, "orgID": "",
            "name": name, "description": "", "charts": [],
            "labelAssociations": []}]
    reply = {"sources": list(sources), "diff": diff, "summary": summary,
             "errors": []}
    if stack_id is not None:
        reply["stackID"] = stack_id
    return reply

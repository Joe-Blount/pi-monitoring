"""Phone alerts for flags the controller publishes.

Each rule names a flag, a published field that reads 1 while something needs
a person and 0 while it does not. The alert goes out when the flag changes,
once, and once more when it clears. A flag that is absent says nothing, so a
restart or a gap in the readings neither raises nor clears anything.

What was last sent for each flag is kept on the card. After a restart the
flag is compared with that record, so a restart or an install sends nothing
that was already sent. A flag seen for the first time sends only when it is
raised.

The post goes out on a thread of its own, one at a time, so a slow or dead
network never holds up the control loop. A post that fails is tried again
after `retry_after`. The topic is the password of the channel, so it is read
from a file when a post is made, and it is never logged or put in a message.
"""

import re
import sys
import threading
import urllib.error
import urllib.request

from . import files

#: The longest a post may take, in seconds.
POST_TIMEOUT = 8.0

#: What a topic may be made of, and how long it may be.
TOPIC_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Rule:
    """One flag and the words sent when it changes. `raised` and `cleared`
    are each a (title, text) pair, or a function of the published fields
    that returns one. `tags` are ntfy tags added to a warning sign when the
    flag is raised and to a check mark when it clears."""

    def __init__(self, field, raised, cleared, priority="high", tags=""):
        self.field = field
        self.raised = raised
        self.cleared = cleared
        self.priority = priority
        self.tags = tags


def _share(fields):
    value = fields.get("pair_share_pct")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return " It carried %.0f%% of the bank's current." % value
    return ""


#: The flags that can be alerted on, by field. A node file names the ones it
#: wants. Another flag is one more entry here.
RULES = {
    rule.field: rule for rule in (
        Rule("pair_quiet",
             lambda fields: (
                 "Weize batteries not carrying load",
                 "The Weize batteries have stopped taking their share of "
                 "the load." + _share(fields) + " Check them."),
             lambda fields: (
                 "Weize batteries carrying load again",
                 "The Weize batteries are taking their share of the load "
                 "again." + _share(fields)),
             tags="battery"),
    )
}


def read_topic(path):
    """The topic in the file, or None when the file is absent or holds
    something that is not a topic."""
    try:
        with open(path) as handle:
            topic = handle.read().strip()
    except OSError:
        return None
    return topic if TOPIC_PATTERN.match(topic) else None


def post(server, topic, title, text, priority, tags):
    """Send one notification. True when the server took it."""
    request = urllib.request.Request(
        "%s/%s" % (server.rstrip("/"), topic), data=text.encode("utf-8"),
        method="POST",
        headers={"Title": title, "Priority": priority, "Tags": tags})
    try:
        with urllib.request.urlopen(request, timeout=POST_TIMEOUT) as answer:
            return 200 <= answer.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _spawn(work):
    threading.Thread(target=work, daemon=True).start()


class Alerts:
    def __init__(self, spec, send=post, spawn=_spawn):
        self.spec = spec
        self._send = send
        self._spawn = spawn
        self._sent = self._read()
        self._busy = False
        self._outcome = None
        self._lock = threading.Lock()
        self._retry_at = {}
        self._started_at = 0.0
        self._unsent_said = False

    def _read(self):
        record = files.read_json(self.spec["state_file"]) or {}
        return {field: record[field] for field in self.spec["flags"]
                if record.get(field) in (0, 1)
                and not isinstance(record.get(field), bool)}

    def _save(self):
        try:
            files.write_json(self.spec["state_file"], self._sent, mode=0o644,
                             durable=True)
        except OSError as exc:
            sys.stderr.write("alerts: could not keep what was sent: %s\n"
                             % exc)

    def _take_outcome(self):
        with self._lock:
            outcome, self._outcome = self._outcome, None
        if outcome is None:
            return
        field, level, ok = outcome
        self._busy = False
        if ok:
            self._sent[field] = level
            self._retry_at.pop(field, None)
            self._unsent_said = False
            self._save()
        else:
            self._retry_at[field] = (self._started_at
                                     + self.spec["retry_after"])
            if not self._unsent_said:
                sys.stderr.write("alerts: a post did not go through, will "
                                 "try again. Is the topic file there and "
                                 "valid?\n")
            self._unsent_said = True

    def step(self, fields, mono_now):
        """Look at the flags and start at most one post."""
        self._take_outcome()
        if self._busy:
            return
        for field in self.spec["flags"]:
            value = fields.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            level = 1 if value >= 0.5 else 0
            known = self._sent.get(field)
            if known == level or (known is None and level == 0):
                if known is None:
                    self._sent[field] = 0
                    self._save()
                continue
            if mono_now < self._retry_at.get(field, float("-inf")):
                continue
            self._start(RULES[field], level, fields, mono_now)
            return

    def _start(self, rule, level, fields, mono_now):
        words = rule.raised if level else rule.cleared
        title, text = words(fields) if callable(words) else words
        title = "%s: %s" % (self.spec["label"], title)
        self._busy = True
        self._started_at = mono_now

        def work():
            ok = False
            try:
                topic = read_topic(self.spec["topic_file"])
                if topic is not None:
                    mark = "warning" if level else "white_check_mark"
                    tags = ",".join(t for t in (mark, rule.tags) if t)
                    ok = bool(self._send(self.spec["server"], topic, title,
                                         text, rule.priority if level
                                         else "default", tags))
            except Exception:
                ok = False
            with self._lock:
                self._outcome = (rule.field, level, ok)
        try:
            self._spawn(work)
        except Exception:
            # No thread to post on: the same as a post that failed.
            self._busy = False
            self._retry_at[rule.field] = mono_now + self.spec["retry_after"]

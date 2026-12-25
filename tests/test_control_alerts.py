"""Phone alerts on the flags the controller publishes."""

import pytest

from monitoring.control import alerts, spec

LABEL = "Blind"


def make(tmp_path, sent, ok=True, flags=("pair_quiet",), topic="secret_topic"):
    topic_file = tmp_path / "topic"
    if topic is not None:
        topic_file.write_text(topic + "\n")
    config = {"label": LABEL, "flags": list(flags),
              "server": "https://ntfy.example",
              "topic_file": str(topic_file),
              "state_file": str(tmp_path / "alerts.json"),
              "retry_after": 600.0}

    def send(server, topic_, title, text, priority, tags):
        sent.append((server, topic_, title, text, priority, tags))
        return ok

    return alerts.Alerts(config, send=send, spawn=lambda work: work()), config


def flag(value, share=1.0):
    return {"pair_quiet": value, "pair_share_pct": share}


def test_a_raised_flag_sends_one_alert_and_no_more(tmp_path):
    sent = []
    watch, _ = make(tmp_path, sent)
    for step in range(5):
        watch.step(flag(1.0), step * 30.0)
    assert len(sent) == 1
    server, topic, title, text, priority, tags = sent[0]
    assert server == "https://ntfy.example"
    assert topic == "secret_topic"
    assert title.startswith(LABEL + ": ")
    assert "1%" in text
    assert priority == "high"
    assert "warning" in tags


def test_a_cleared_flag_sends_one_alert_after_a_raised_one(tmp_path):
    sent = []
    watch, _ = make(tmp_path, sent)
    watch.step(flag(1.0), 0.0)
    watch.step(flag(1.0), 30.0)
    watch.step(flag(0.0, 30.0), 60.0)
    watch.step(flag(0.0, 30.0), 90.0)
    assert len(sent) == 2
    assert sent[1][4] == "default"
    assert "white_check_mark" in sent[1][5]


def test_a_flag_first_seen_clear_sends_nothing(tmp_path):
    sent = []
    watch, _ = make(tmp_path, sent)
    watch.step(flag(0.0, 30.0), 0.0)
    watch.step(flag(0.0, 30.0), 30.0)
    assert sent == []
    watch.step(flag(1.0), 60.0)
    assert len(sent) == 1


def test_a_missing_flag_says_nothing_and_changes_nothing(tmp_path):
    sent = []
    watch, config = make(tmp_path, sent)
    watch.step(flag(1.0), 0.0)
    for step in range(1, 5):
        watch.step({}, step * 30.0)
    watch.step(flag(1.0), 200.0)
    assert len(sent) == 1


def test_a_restart_repeats_nothing_that_was_sent(tmp_path):
    sent = []
    watch, config = make(tmp_path, sent)
    watch.step(flag(1.0), 0.0)
    watch.step(flag(1.0), 30.0)
    again = alerts.Alerts(config, send=lambda *a: sent.append(a) or True,
                          spawn=lambda work: work())
    again.step(flag(1.0), 0.0)
    assert len(sent) == 1
    again.step(flag(0.0, 30.0), 30.0)
    assert len(sent) == 2


def test_a_failed_post_is_tried_again_after_the_retry_time(tmp_path):
    sent = []
    watch, _ = make(tmp_path, sent, ok=False)
    watch.step(flag(1.0), 0.0)
    watch.step(flag(1.0), 30.0)
    assert len(sent) == 1
    watch.step(flag(1.0), 700.0)
    assert len(sent) == 2


def test_a_failed_post_is_not_recorded_as_sent(tmp_path):
    sent = []
    watch, config = make(tmp_path, sent, ok=False)
    watch.step(flag(1.0), 0.0)
    watch.step(flag(1.0), 30.0)
    again = alerts.Alerts(config, send=lambda *a: sent.append(a) or True,
                          spawn=lambda work: work())
    again.step(flag(1.0), 0.0)
    assert len(sent) == 2


def test_no_topic_sends_nothing_and_keeps_trying(tmp_path):
    sent = []
    watch, config = make(tmp_path, sent, topic=None)
    watch.step(flag(1.0), 0.0)
    assert sent == []
    open(config["topic_file"], "w").write("late_topic\n")
    watch.step(flag(1.0), 700.0)
    assert [s[1] for s in sent] == ["late_topic"]


@pytest.mark.parametrize("text", ["", "has space", "a/b", "x" * 65, "é"])
def test_a_topic_that_is_not_a_topic_is_not_used(tmp_path, text):
    path = tmp_path / "t"
    path.write_text(text)
    assert alerts.read_topic(str(path)) is None


def test_the_topic_never_reaches_the_log_or_a_message(tmp_path, capsys):
    sent = []
    watch, _ = make(tmp_path, sent, ok=False)
    watch.step(flag(1.0), 0.0)
    out = capsys.readouterr()
    assert "secret_topic" not in out.err + out.out
    assert "secret_topic" not in sent[0][2] + sent[0][3]


def test_a_post_in_flight_holds_back_the_next_one(tmp_path):
    started = []
    config = make(tmp_path, [])[1]
    watch = alerts.Alerts(config, send=lambda *a: True,
                          spawn=lambda work: started.append(work))
    watch.step(flag(1.0), 0.0)
    watch.step(flag(1.0), 30.0)
    assert len(started) == 1
    started[0]()
    watch.step(flag(0.0, 30.0), 60.0)
    assert len(started) == 2


def test_a_send_that_raises_counts_as_a_failed_post(tmp_path):
    config = make(tmp_path, [])[1]

    def broken(*_):
        raise RuntimeError("boom")
    watch = alerts.Alerts(config, send=broken, spawn=lambda work: work())
    watch.step(flag(1.0), 0.0)
    watch.step(flag(1.0), 30.0)
    assert watch._sent == {}


# -- the node file -------------------------------------------------------

class Node:
    def __init__(self, block):
        self.control = {} if block is None else {"alerts": block}


def test_a_node_with_no_alerts_block_has_none():
    assert spec.load_alerts(Node(None)) is None


def test_the_defaults_are_filled_in():
    parsed = spec.load_alerts(Node({"label": "Blind",
                                    "flags": ["pair_quiet"]}))
    assert parsed["server"] == "https://ntfy.sh"
    assert parsed["topic_file"] == "/etc/monitoring/ntfy-topic"
    assert parsed["retry_after"] == 600.0


@pytest.mark.parametrize("block", [
    {"flags": ["pair_quiet"]},
    {"label": "", "flags": ["pair_quiet"]},
    {"label": "B"},
    {"label": "B", "flags": []},
    {"label": "B", "flags": ["no_such_flag"]},
    {"label": "B", "flags": ["pair_quiet", "pair_quiet"]},
    {"label": "B", "flags": ["pair_quiet"], "server": "http://ntfy.sh"},
    {"label": "B", "flags": ["pair_quiet"], "topic_file": "topic"},
    {"label": "B", "flags": [["pair_quiet"]]},
    {"label": "B", "flags": [{"a": 1}]},
    {"label": "B\n", "flags": ["pair_quiet"]},
    {"label": "B\u00e9", "flags": ["pair_quiet"]},
    {"label": "B", "flags": ["pair_quiet"], "server": "https://"},
    {"label": "B", "flags": ["pair_quiet"], "typo": 1},
    {"label": "B", "flags": ["pair_quiet"], "retry_after": "0s"},
    {"label": "B", "flags": ["pair_quiet"], "topic_file": "/a",
     "state_file": "/a"},
])
def test_a_wrong_alerts_block_is_refused(block):
    with pytest.raises(spec.SpecError):
        spec.load_alerts(Node(block))


# -- the post --------------------------------------------------------------

class Answer:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_the_post_goes_to_the_topic_with_the_words_in_headers(monkeypatch):
    seen = {}

    def fake(request, timeout):
        seen["url"] = request.full_url
        seen["body"] = request.data
        seen["headers"] = dict(request.header_items())
        seen["timeout"] = timeout
        return Answer(200)
    monkeypatch.setattr(alerts.urllib.request, "urlopen", fake)
    assert alerts.post("https://ntfy.example/", "t0pic", "Title", "Body",
                       "high", "warning,battery") is True
    assert seen["url"] == "https://ntfy.example/t0pic"
    assert seen["body"] == b"Body"
    assert seen["headers"]["Title"] == "Title"
    assert seen["headers"]["Priority"] == "high"
    assert seen["headers"]["Tags"] == "warning,battery"
    assert seen["timeout"] == alerts.POST_TIMEOUT


@pytest.mark.parametrize("failure", [
    alerts.urllib.error.URLError("down"), TimeoutError("slow"),
    ConnectionResetError("reset")])
def test_a_post_that_cannot_reach_the_server_is_a_failure(monkeypatch,
                                                          failure):
    def fake(request, timeout):
        raise failure
    monkeypatch.setattr(alerts.urllib.request, "urlopen", fake)
    assert alerts.post("https://x", "t", "T", "B", "high", "") is False


def test_a_post_the_server_refuses_is_a_failure(monkeypatch):
    def fake(request, timeout):
        raise alerts.urllib.error.HTTPError(request.full_url, 429, "no",
                                            {}, None)
    monkeypatch.setattr(alerts.urllib.request, "urlopen", fake)
    assert alerts.post("https://x", "t", "T", "B", "high", "") is False


def test_a_thread_that_cannot_start_counts_as_a_failed_post(tmp_path):
    config = make(tmp_path, [])[1]

    def refuse(_work):
        raise RuntimeError("can't start new thread")
    watch = alerts.Alerts(config, send=lambda *a: True, spawn=refuse)
    watch.step(flag(1.0), 0.0)
    assert watch._busy is False
    sent = []
    watch._spawn = lambda work: (sent.append(1), work())
    watch.step(flag(1.0), 30.0)
    assert sent == []
    watch.step(flag(1.0), 700.0)
    assert sent == [1]

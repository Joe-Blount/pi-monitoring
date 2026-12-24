"""Settings every test shares."""

import pytest

from monitoring import runner
from monitoring.control import clock, relay


@pytest.fixture(autouse=True)
def kernel_releases_freed_outputs(tmp_path, monkeypatch):
    """Tests run as on a kernel that frees an output as an input, whatever
    the machine running them reports. A test about the other kind of kernel
    points the setting at a file of its own."""
    monkeypatch.setattr(relay, "PERSIST_PARAMETER",
                        str(tmp_path / "no-such-kernel-setting"))


@pytest.fixture(autouse=True)
def clock_is_synchronised(tmp_path_factory, monkeypatch):
    """Tests run on a clock the time synchronisation daemon has synchronised,
    whatever the machine running them reports. A test about an untrusted
    clock points the marker at a file that does not exist. The marker is
    kept out of the test's own directory, which some tests list."""
    marker = tmp_path_factory.mktemp("clock") / "time-synchronised"
    marker.write_text("")
    monkeypatch.setenv(clock.SYNCHRONISED_VAR, str(marker))


@pytest.fixture(autouse=True)
def wall_clock_is_trusted(monkeypatch):
    """Tests run as on a machine whose clock is trusted, whatever the machine
    running them reports. A test about an untrusted clock sets its own."""
    monkeypatch.setattr(runner, "clock_trusted", lambda: True)

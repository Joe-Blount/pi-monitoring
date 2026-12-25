import os
import pathlib

import pytest

from monitoring.drivers.base import DriverError
from monitoring.drivers.dht import DhtDriver

IIO = str(pathlib.Path(__file__).resolve().parent / "fixtures" / "iio")


def driver(**params):
    params.setdefault("iio_root", IIO)
    params.setdefault("retries", 0)
    return DhtDriver("box", params, {})


def test_a_reading_is_converted_to_fahrenheit_and_percent():
    """The kernel reports thousandths. One unit system, converted here."""
    # 26125 is 26.125 C, which is 79.0 F. 50100 is 50.1 percent.
    assert driver().read() == {"temp": 79.0, "humidity": 50.1}


def test_the_sensor_is_found_by_name_not_by_being_first(tmp_path):
    """An industrial I/O bus carries unrelated devices. Picking the first
    would read a pressure sensor and call it humidity."""
    first = tmp_path / "iio:device0"
    first.mkdir()
    (first / "name").write_text("bmp280")

    second = tmp_path / "iio:device1"
    second.mkdir()
    (second / "name").write_text("dht11")
    (second / "in_temp_input").write_text("21000")
    (second / "in_humidityrelative_input").write_text("44000")

    values = DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0},
                       {}).read()
    assert values["humidity"] == 44.0


def test_a_device_can_be_named_explicitly_when_several_are_present(tmp_path):
    for index, name in enumerate(("dht11", "dht11")):
        d = tmp_path / ("iio:device%d" % index)
        d.mkdir()
        (d / "name").write_text(name)
        (d / "in_temp_input").write_text("20000")
        (d / "in_humidityrelative_input").write_text("%d000" % (40 + index))
    chosen = DhtDriver("box", {"iio_root": str(tmp_path),
                               "iio_device": "iio:device1", "retries": 0}, {})
    assert chosen.read()["humidity"] == 41.0


def test_two_sensors_and_no_choice_is_refused_rather_than_guessed(tmp_path):
    for index in (0, 1):
        d = tmp_path / ("iio:device%d" % index)
        d.mkdir()
        (d / "name").write_text("dht11")
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0}, {}).read()
    assert "which one" in str(exc.value)


def test_a_missing_sensor_gives_the_line_to_add_and_says_to_reboot(tmp_path):
    """The overlay is named dht11 whatever sensor is attached, which is the
    commonest reason people conclude a DHT22 is unsupported."""
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "pin": 17, "retries": 0}, {}).read()
    message = str(exc.value)
    assert "dtoverlay=dht11,gpiopin=17" in message
    assert "reboot" in message
    assert "DHT22 included" in message


@pytest.mark.parametrize("unreadable,answering", [
    ("in_humidityrelative_input", "in_temp_input"),
    ("in_temp_input", "in_humidityrelative_input"),
])
def test_one_channel_failing_refuses_the_whole_reading(tmp_path, unreadable,
                                                       answering):
    """The kernel reports a failed checksum as an ordinary read error, and
    these sensors fail often enough that it must never become a value.

    Keeping the channel that answered is the tempting repair and it is
    wrong. Both values come from one frame. The kernel marks its cache fresh
    once the checksum passes, before it decides whether it understands the
    payload, and leaves the stored pair alone when it does not, so the file
    read after a failed read answers from the cache without an error. On the
    hardware this shows as whichever channel is read first failing while the
    other returns the same numbers forever. Half a reading here is a frozen
    reading wearing a current timestamp.

    Either order, because the trap is in whichever channel is read second.
    """
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / answering).write_text("20000")
    # A directory where a file should be: reading it raises, as a refused
    # frame does on real hardware.
    (device / unreadable).mkdir()
    with pytest.raises(DriverError):
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0}, {}).read()


@pytest.mark.parametrize("humidity,why", [
    ("150000", "above any possible humidity"),
    ("-1000", "below zero"),
])
def test_an_implausible_humidity_is_refused(tmp_path, humidity, why):
    """The checksum cannot catch a value that is well formed and plainly
    wrong, so plausibility is checked here."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("20000")
    (device / "in_humidityrelative_input").write_text(humidity)
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0}, {}).read()
    assert "not plausible" in str(exc.value)


def test_an_implausible_temperature_is_refused(tmp_path):
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("200000")      # 200 C
    (device / "in_humidityrelative_input").write_text("50000")
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0}, {}).read()
    assert "not plausible" in str(exc.value)


def test_the_plausible_range_is_configurable(tmp_path):
    """Using a bound the default would also accept proves nothing: the
    parameter could be ignored entirely and the test would pass."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("-30000")      # -30 C, -22 F
    (device / "in_humidityrelative_input").write_text("50000")

    # The default floor is -40 F, so -22 F is accepted.
    assert DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0},
                     {}).read()["temp"] == -22.0

    # Raise the floor above it and the same reading must now be refused.
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0,
                          "min_temp_f": 0.0}, {}).read()
    assert "not plausible" in str(exc.value)


def test_retries_are_attempted_and_the_waits_are_spaced(tmp_path, monkeypatch):
    """A single failure is routine. Retrying immediately would return the same
    stale answer, so attempts are spaced by the sensor's own interval."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("20000")
    (device / "in_humidityrelative_input").write_text("150000")   # implausible

    slept = []
    monkeypatch.setattr("monitoring.drivers.dht.time.sleep", slept.append)
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 3}, {}).read()
    assert slept == [2.0, 2.0, 2.0]
    assert "4 attempts" in str(exc.value)


def test_a_later_attempt_can_succeed(tmp_path, monkeypatch):
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("20000")
    humidity = device / "in_humidityrelative_input"
    humidity.write_text("150000")

    def fix_it_then(_seconds):
        humidity.write_text("45000")

    monkeypatch.setattr("monitoring.drivers.dht.time.sleep", fix_it_then)
    assert DhtDriver("box", {"iio_root": str(tmp_path), "retries": 3},
                     {}).read()["humidity"] == 45.0


def test_the_failure_message_points_at_the_kernel_log_then_at_wiring(
        tmp_path, monkeypatch):
    """A sensor the kernel refuses to classify answers perfectly, so the
    message must not send the reader to the wiring first."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("20000")
    (device / "in_humidityrelative_input").write_text("150000")
    monkeypatch.setattr("monitoring.drivers.dht.time.sleep", lambda _s: None)
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": 1}, {}).read()
    message = str(exc.value)
    assert "kernel log" in message
    assert message.index("kernel log") < message.index("pull-up")
    assert "pull-up" in message and "gpiopin" in message


@pytest.mark.parametrize("retries,expected", [(0, "1 attempt"), (3, "4 attempt")])
def test_the_failure_message_counts_the_attempts_made(tmp_path, monkeypatch,
                                                      retries, expected):
    """The reasons are deduplicated before they are printed, so counting
    them after that would report a number of attempts that never happened:
    four identical failures would be announced as one attempt."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").mkdir()
    (device / "in_humidityrelative_input").mkdir()
    monkeypatch.setattr("monitoring.drivers.dht.time.sleep", lambda _s: None)
    with pytest.raises(DriverError) as exc:
        DhtDriver("box", {"iio_root": str(tmp_path), "retries": retries},
                  {}).read()
    assert expected in str(exc.value)


def test_check_reports_presence_even_when_a_reading_fails(tmp_path):
    """Being present matters more than one reading succeeding, because a
    single failure is routine for this sensor."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text("dht11")
    (device / "in_temp_input").write_text("20000")
    (device / "in_humidityrelative_input").write_text("150000")
    detail = DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0}, {}).check()
    assert "present" in detail and "not unusual" in detail


def test_check_reports_the_values_when_it_works():
    assert "79.0 F" in driver().check()




# --- the name the kernel actually reports ----------------------------------

def _iio(tmp_path, devices):
    """Build an industrial I/O tree: {device number: reported name}."""
    root = tmp_path / "iio"
    for number, reported in devices.items():
        d = root / ("iio:device%d" % number)
        d.mkdir(parents=True)
        (d / "name").write_text(reported + "\n")
    return str(root)


def test_a_sensor_is_found_under_the_name_the_kernel_really_uses(tmp_path):
    """The kernel names the device after its device tree node, including a
    unit address: GPIO17 reports dht11@11, not dht11. An exact comparison
    finds nothing on a real machine, which is a mistake only hardware shows."""
    root = _iio(tmp_path, {0: "dht11@11"})
    driver = DhtDriver("box", {"iio_root": root, "pin": 17}, {})
    assert driver._device_path().endswith("iio:device0")


def test_a_sensor_with_no_unit_address_is_still_found(tmp_path):
    """Older kernels report the bare name. Both must work."""
    root = _iio(tmp_path, {0: "dht11"})
    driver = DhtDriver("box", {"iio_root": root, "pin": 17}, {})
    assert driver._device_path().endswith("iio:device0")


def test_two_sensors_are_told_apart_by_the_pin_in_their_name(tmp_path):
    """The unit address is the GPIO in hexadecimal, so it is the only thing
    that distinguishes two of these. Refusing to choose would be worse: both
    would be unreadable rather than one."""
    root = _iio(tmp_path, {0: "dht11@11", 1: "dht11@18"})     # GPIO 17 and 24
    assert DhtDriver("a", {"iio_root": root, "pin": 17}, {})._device_path() \
        .endswith("iio:device0")
    assert DhtDriver("b", {"iio_root": root, "pin": 24}, {})._device_path() \
        .endswith("iio:device1")


def test_a_sensor_on_a_different_pin_is_not_offered(tmp_path):
    """Reading the wrong sensor silently is worse than reporting none."""
    root = _iio(tmp_path, {0: "dht11@11"})
    driver = DhtDriver("box", {"iio_root": root, "pin": 24}, {})
    with pytest.raises(DriverError) as raised:
        driver._device_path()
    assert "no DHT sensor" in str(raised.value)


def test_another_kind_of_iio_device_is_ignored(tmp_path):
    """A pressure sensor on the same bus must not be read as a thermometer."""
    root = _iio(tmp_path, {0: "bmp280", 1: "dht11@11"})
    driver = DhtDriver("box", {"iio_root": root, "pin": 17}, {})
    assert driver._device_path().endswith("iio:device1")


def test_the_unit_address_is_read_as_hexadecimal():
    """GPIO 17 appears as @11, not @17. Reading it as decimal would match the
    wrong sensor on a machine with two."""
    assert DhtDriver._reported_pin("dht11@11") == 17
    assert DhtDriver._reported_pin("dht11@4") == 4
    assert DhtDriver._reported_pin("dht11") is None


# -- frames the kernel received and refused ---------------------------------

def refusing(tmp_path, monkeypatch, lines, before=(), name="dht11@3"):
    """A sensor whose first read fails the way a refused frame does, with
    `lines` logged during that read and `before` logged earlier."""
    device = tmp_path / "iio:device0"
    device.mkdir()
    (device / "name").write_text(name)
    log = tmp_path / "kmsg"
    log.write_text("".join(before))
    read = DhtDriver("box", {"iio_root": str(tmp_path), "retries": 0,
                             "kernel_log": str(log)}, {})

    def fails(self, path, filename):
        with open(str(log), "a") as handle:
            handle.write("".join(lines))
        raise DriverError("the sensor did not answer (Invalid argument)")
    monkeypatch.setattr(DhtDriver, "_scaled", fails)
    return read


def record(numbers, device="dht11@3", seq=1):
    return ("4,%d,1000,-;dht11 %s: Don't know how to decode data: %s\n"
            " SUBSYSTEM=platform\n DEVICE=+platform:%s\n"
            % (seq, device, " ".join(str(n) for n in numbers), device))


def test_a_frame_with_the_sign_bit_set_is_read_as_below_zero(tmp_path,
                                                             monkeypatch):
    # 22 whole, 6 tenths, sign bit: -22.6 C is -8.7 F.
    read = refusing(tmp_path, monkeypatch, [record((61, 0, 22, 128 + 6))])
    assert read.read() == {"temp": -8.7, "humidity": 61.0}


def test_a_frame_with_tenths_the_kernel_refuses_is_read_exactly(tmp_path,
                                                                monkeypatch):
    read = refusing(tmp_path, monkeypatch, [record((64, 0, 22, 6))])
    assert read.read() == {"temp": 72.7, "humidity": 64.0}


def test_negative_zero_reads_as_freezing(tmp_path, monkeypatch):
    read = refusing(tmp_path, monkeypatch, [record((61, 0, 0, 128))])
    assert read.read() == {"temp": 32.0, "humidity": 61.0}


def test_the_newest_refused_frame_of_the_read_is_used(tmp_path, monkeypatch):
    read = refusing(tmp_path, monkeypatch,
                    [record((61, 0, 3, 128), seq=2),
                     record((62, 0, 2, 128), seq=3)])
    assert read.read() == {"temp": 28.4, "humidity": 62.0}


def test_a_frame_logged_before_the_read_is_never_published(tmp_path,
                                                           monkeypatch):
    read = refusing(tmp_path, monkeypatch, [],
                    before=[record((61, 0, 3, 128))])
    with pytest.raises(DriverError):
        read.read()


def test_a_frame_from_another_sensor_is_not_used(tmp_path, monkeypatch):
    read = refusing(tmp_path, monkeypatch,
                    [record((61, 0, 3, 128), device="dht11@11")])
    with pytest.raises(DriverError):
        read.read()


@pytest.mark.parametrize("numbers", [
    (61, 12, 3, 128),     # humidity decimal that cannot be a tenth
    (61, 0, 3, 128 + 40),  # temperature decimal that cannot be a tenth
    (61, 0, 200, 0),      # whole part beyond any sensor's range
])
def test_numbers_that_are_not_a_whole_part_and_a_tenth_are_not_used(
        tmp_path, monkeypatch, numbers):
    read = refusing(tmp_path, monkeypatch, [record(numbers)])
    with pytest.raises(DriverError):
        read.read()


def test_an_unreadable_kernel_log_leaves_a_failed_read_failed(tmp_path,
                                                              monkeypatch):
    read = refusing(tmp_path, monkeypatch, [record((61, 0, 3, 128))])
    read.kernel_log = str(tmp_path / "missing")
    with pytest.raises(DriverError):
        read.read()


def test_a_decoded_frame_still_has_to_be_plausible(tmp_path, monkeypatch):
    read = refusing(tmp_path, monkeypatch, [record((61, 0, 100, 128 + 5))])
    with pytest.raises(DriverError) as exc:
        read.read()
    assert "not plausible" in str(exc.value)

"""VE.Direct HEX frames: the check byte, the byte order and the replies."""

import pytest

from monitoring.drivers import vedirect_hex as hexp


def test_a_ping_has_the_check_the_protocol_document_gives():
    assert hexp.ping() == b":154\n"


def test_a_frame_is_read_back_with_its_command_and_data():
    command, data = hexp.parse(b":A0102000543\n")
    assert command == hexp.ASYNC
    assert data == bytes([0x01, 0x02, 0x00, 0x05])


def test_a_get_names_the_register_little_endian_with_zero_flags():
    sent = hexp.get(hexp.ABSORPTION_TIME_LIMIT)
    assert sent.startswith(b":7FBED00")
    command, data = hexp.parse(sent)
    assert command == hexp.GET and data == bytes([0xFB, 0xED, 0x00])


def test_a_set_carries_the_value_little_endian_in_its_size():
    sent = hexp.set_value(hexp.ABSORPTION_TIME_LIMIT, 800, 2)
    command, data = hexp.parse(sent)
    assert command == hexp.SET
    assert data == bytes([0xFB, 0xED, 0x00, 0x20, 0x03])


def test_a_get_reply_gives_the_register_the_flags_and_the_value():
    reply = hexp.frame(hexp.GET, bytes([0xFB, 0xED, 0x00, 0x20, 0x03]))
    register, flags, value = hexp.get_reply(*hexp.parse(reply))
    assert register == hexp.ABSORPTION_TIME_LIMIT
    assert flags == 0
    assert hexp.unsigned(value) == 800


@pytest.mark.parametrize("line", [
    b"", b"7FBED00", b":", b":7FBED0070",
    b":7fbed0070\n", b":7FBED00G0\n", b":7FBED0071\n"])
def test_a_damaged_frame_is_refused(line):
    with pytest.raises(hexp.HexError):
        hexp.parse(line)


def test_a_reply_to_another_command_is_not_a_get_reply():
    with pytest.raises(hexp.HexError):
        hexp.get_reply(hexp.PING, b"\x00\x00\x00")

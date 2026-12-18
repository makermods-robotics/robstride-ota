import struct
from unittest.mock import Mock

import pytest

from robstride_ota.cli import simulate
from robstride_ota.protocol import MAX_BYTES, Image, Target, UpdateError
from robstride_ota.simulator import Receiver


@pytest.mark.parametrize("length", [8, 9, 16, 101160, MAX_BYTES])
def test_roundtrip(length):
    data = (bytes(range(256)) * (length // 256 + 1))[:length]
    assert simulate(Image(data, "fake"))["packets"] == (length + 7) // 8


def test_reference_frames():
    replies = [(0x2FE, Receiver.uid)] + [
        (k << 24 | 0x2FD, bytes(8)) for k in (11, 12, 13, 13, 14)
    ]
    bus = Mock()
    bus.exchange.side_effect = replies
    Target(bus, 2).transfer(Image(b"123456789", "test"), Receiver.uid.hex(), Mock())
    assert [c.args for c in bus.exchange.call_args_list] == [
        (0xFD02, bytes(8)),
        (0x0B00FD02, Receiver.uid),
        (0x0C00FD02, struct.pack("<II", 9, 2)),
        (0x0D000002, b"12345678"),
        (0x0D000102, b"9" + b"\xff" * 7),
        (0x0E000002, struct.pack("<II", 2, 0)),
    ]


@pytest.mark.parametrize(
    "reply",
    [
        (0x3FE, Receiver.uid),
        (0x2FD, Receiver.uid),
        (0x102FE, Receiver.uid),
        (0x2FE, b"x"),
        (0x2FE, bytes(8)),
        (0x2FE, b"\xff" * 8),
    ],
)
def test_foreign_or_malformed_uid(reply):
    bus = Mock()
    bus.exchange.return_value = reply
    with pytest.raises(UpdateError):
        Target(bus, 2).uid()


def test_pin_uid_before_start():
    bus = Receiver()
    with pytest.raises(UpdateError, match="MCU changed"):
        Target(bus, 2).transfer(Image(bytes(8), "test"), "ab" * 8, Mock())
    assert bus.frames == 1


@pytest.mark.parametrize("code", [0x0F, 0xF0])
def test_requested_rewind(code):
    bus = Mock()
    ok = (0xD0002FD, bytes(8))
    bus.exchange.side_effect = [
        (0x2FE, Receiver.uid),
        (0xB0002FD, bytes(8)),
        (0xC0002FD, bytes(8)),
        ok,
        (0xD0002FD | (code << 16), bytes(8)),
        ok,
        ok,
        (0xE0002FD, bytes(8)),
    ]
    Target(bus, 2).transfer(Image(b"a" * 16, "test"), Receiver.uid.hex(), Mock())
    assert [c.args[0] >> 8 & 65535 for c in bus.exchange.call_args_list[3:-1]] == [
        0,
        1,
        0,
        1,
    ]


@pytest.mark.parametrize(
    "bad",
    [
        (0xB0002FD, bytes(8)),
        (0xD0003FD, bytes(8)),
        (0xD0002FE, bytes(8)),
        (0xD0002FD, b""),
        (0xDF002FD, b"\x01" + bytes(7)),
        (0xD0102FD, bytes(8)),
        TimeoutError(),
        KeyboardInterrupt(),
    ],
)
def test_abort_without_end_or_blind_retry(bad):
    bus = Mock()
    bus.exchange.side_effect = [
        (0x2FE, Receiver.uid),
        (0xB0002FD, bytes(8)),
        (0xC0002FD, bytes(8)),
        bad,
    ]
    with pytest.raises(UpdateError, match="packet 0"):
        Target(bus, 2).transfer(Image(b"a" * 8, "test"), Receiver.uid.hex(), Mock())
    assert bus.exchange.call_count == 4


def test_repeated_nack_is_bounded():
    bus = Mock()
    bus.exchange.side_effect = [
        (0x2FE, Receiver.uid),
        (0xB0002FD, bytes(8)),
        (0xC0002FD, bytes(8)),
    ] + [(0xDF002FD, bytes(8))] * 8
    with pytest.raises(UpdateError, match="Refused resume"):
        Target(bus, 2).transfer(Image(b"a" * 8, "test"), Receiver.uid.hex(), Mock())
    assert bus.exchange.call_count == 7


@pytest.mark.parametrize("kind", [11, 12, 14])
def test_stage_rejection(kind):
    bus = Mock()
    bus.exchange.side_effect = [(0x2FE, Receiver.uid)] + [
        (k << 24 | 0x2FD | (0xF00000 if k == kind else 0), bytes(8))
        for k in range(11, 15)
    ]
    with pytest.raises(UpdateError, match="rejected"):
        Target(bus, 2).transfer(Image(b"a" * 8, "test"), Receiver.uid.hex(), Mock())
    assert bus.exchange.call_count == kind - 9


@pytest.mark.parametrize("size", [0, MAX_BYTES + 1])
def test_invalid_transfer_size_never_opens_session(size):
    link = Mock()
    with pytest.raises(UpdateError, match="Firmware"):
        Target(link, 2).transfer(Image(bytes(size), "test"), Receiver.uid.hex(), Mock())
    link.exchange.assert_not_called()

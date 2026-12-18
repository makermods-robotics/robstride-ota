import struct
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from robstride_ota import transport
from robstride_ota.protocol import Image, Target, UpdateError, stage_private
from robstride_ota.simulator import Receiver


class Identifier(int):
    extended = True


@pytest.fixture
def bus():
    device = Mock(error=None, error_frames=0, rx_overflows=0)
    session = transport.Session(device, timeout=0.001)
    return device, session, device.set_recv_callback.call_args[0][0]


def test_timeout_does_not_resend(bus):
    dev, session, _ = bus
    with pytest.raises(UpdateError, match="No reply"):
        Target(session, 2).uid()
    dev.send.assert_called_once_with(0xFD02, bytes(8), extended=True)


@pytest.mark.parametrize(
    "error", ["error", "error_frames", "rx_overflows", "unsolicited", "overflow"]
)
def test_fault_before_send(bus, error):
    dev, session, receive = bus
    if error in ("unsolicited", "overflow"):
        for _ in range(10 if error == "overflow" else 1):
            receive(Identifier(0x2FE), Receiver.uid)
    else:
        setattr(dev, error, 1)
    with pytest.raises(UpdateError):
        Target(session, 2).uid()
    dev.send.assert_not_called()


@pytest.mark.parametrize("error", ["standard", "duplicate"])
def test_untrusted_response(bus, error):
    dev, session, receive = bus

    def respond(*args, **kwargs):
        if error == "standard":
            receive(0x2FE, Receiver.uid)
        else:
            receive(Identifier(0x2FE), Receiver.uid)
            receive(Identifier(0x2FE), Receiver.uid)

    dev.send.side_effect = respond
    with pytest.raises(UpdateError):
        Target(session, 2).uid()


@pytest.mark.parametrize("serials", [[], ["different"], ["adapter", "adapter"]])
def test_usb_serial_must_be_unique(serials, monkeypatch):
    api = Mock()
    api.list_adapters.return_value = [{"serial": s} for s in serials]
    monkeypatch.setattr(transport, "sdk", lambda: api)
    with pytest.raises(UpdateError), transport.connect("adapter"):
        pytest.fail()
    api.GsUsbBackend.assert_not_called()


def test_close_on_error(monkeypatch, bus):
    dev, _, _ = bus
    api = Mock()
    api.list_adapters.return_value = [{"serial": "a"}, {"serial": "b"}]
    api.GsUsbBackend.return_value = dev
    monkeypatch.setattr(transport, "sdk", lambda: api)
    monkeypatch.setattr(transport, "time", SimpleNamespace(sleep=lambda _: None))
    with pytest.raises(RuntimeError), transport.connect("a"):
        raise RuntimeError("disconnect")
    api.GsUsbBackend.assert_called_once_with(port="gs_usb:a", bitrate=1_000_000)
    dev.close.assert_called_once()


def test_full_sdk_usb_roundtrip_without_hardware(monkeypatch):
    sdk = pytest.importorskip("maker_arm.transport.gs_usb")
    monkeypatch.setattr(transport, "time", SimpleNamespace(sleep=lambda _: None))
    packet = struct.Struct("<IIBBBB8s")
    backend = sdk.GsUsbBackend()
    virtual = Receiver(reject_once=1234)

    class VirtualUsb:
        def write(self, ep, raw, timeout):
            echo, ident, dlc, _channel, _flags, _, data = packet.unpack(raw)
            assert echo != 0xFFFFFFFF and ident & 0x80000000 and dlc == 8
            reply, payload = virtual.exchange(ident & 0x1FFFFFFF, data)
            backend._handle(raw)
            backend._handle(
                packet.pack(0xFFFFFFFF, reply | 0x80000000, 8, 0, 0, 0, payload)
            )
            return len(raw)

    backend._dev = VirtualUsb()
    target = Target(transport.Session(backend), 2)
    image = Image((bytes(range(256)) * 396)[:101160], "test")
    target.transfer(image, virtual.uid.hex(), lambda *_: None)
    assert virtual.stage is None and virtual.received == image.data
    assert not backend._pending


def test_targeted_protocol_round_trip(bus):
    dev, session, receive = bus
    replies = iter([2, Identifier(0x2FE), Identifier(0x2FE)])
    dev.send.side_effect = lambda *a, **kw: receive(next(replies), Receiver.uid)
    uid = stage_private(session, 2)
    assert uid == Receiver.uid.hex()
    Target(session, 2).stage_mit(uid)
    assert dev.send.call_args_list == [
        call(2, bytes.fromhex("ff ff ff ff ff ff 00 fd"), extended=False),
        call(0xFD02, bytes(8), extended=True),
        call(0x1900FD02, bytes.fromhex("01 02 03 04 05 06 02 00"), extended=True),
    ]


@pytest.mark.parametrize("motor", [0, 128, 255])
def test_no_broadcast_switch(bus, motor):
    dev, session, _ = bus
    with pytest.raises(UpdateError):
        stage_private(session, motor)
    dev.send.assert_not_called()


@pytest.mark.parametrize(
    "reply, payload",
    [
        (Identifier(2), Receiver.uid),
        (0xFD, bytes([2]) + bytes(7)),
        (3, Receiver.uid),
        (2, bytes(8)),
        (2, b"\xff" * 8),
        (2, b"short"),
    ],
)
def test_refuse_unverified_switch_without_retry(bus, reply, payload):
    dev, session, receive = bus
    dev.send.side_effect = lambda *a, **kw: receive(reply, payload)
    with pytest.raises(UpdateError):
        stage_private(session, 2)
    dev.send.assert_called_once()


@pytest.mark.parametrize("wrong_first", [True, False])
def test_return_checks_uid_before_and_after_command(bus, wrong_first):
    dev, session, receive = bus
    replies = iter(
        [bytes(range(8))] if wrong_first else [Receiver.uid, bytes(range(8))]
    )
    dev.send.side_effect = lambda *a, **kw: receive(Identifier(0x2FE), next(replies))
    with pytest.raises(UpdateError):
        Target(session, 2).stage_mit(Receiver.uid.hex())
    assert dev.send.call_count == (1 if wrong_first else 2)


def test_opt_in_start_timeout_repeats_once(bus):
    dev, session, receive = bus
    dev._pending = set()
    session.retry_start = True

    def respond(ident, data, extended):
        if dev.send.call_count == 2:
            receive(Identifier(0x0B0002FD), bytes(8))

    dev.send.side_effect = respond
    assert session.exchange(0x0B00FD02, Receiver.uid) == (0x0B0002FD, bytes(8))
    assert session.start_repeated
    assert (
        dev.send.call_args_list == [call(0x0B00FD02, Receiver.uid, extended=True)] * 2
    )


@pytest.mark.parametrize(
    "enabled, ident, sends",
    [
        (False, 0x0B00FD02, 1),
        (True, 0x0B00FD02, 2),
        (True, 0x0B00FD00, 1),
        (True, 0x0B00FDFF, 1),
        (True, 0x0C00FD02, 1),
        (True, 0x0D00FD02, 1),
        (True, 0x0E000002, 1),
    ],
)
def test_start_timeout_bound(bus, enabled, ident, sends):
    dev, session, _ = bus
    dev._pending = set()
    session.retry_start = enabled
    with pytest.raises(transport.NoReply):
        session.exchange(ident, Receiver.uid)
    assert dev.send.call_count == sends


@pytest.mark.parametrize("problem", ["late", "error", "pending", "foreign", "rejected"])
def test_no_repeat_after_transport_fault_or_frame(bus, problem, monkeypatch):
    dev, session, receive = bus
    dev._pending = {1} if problem == "pending" else set()
    session.retry_start = True

    def on_send(*args, **kwargs):
        if problem == "error":
            dev.error_frames = 1
        if problem == "foreign":
            receive(Identifier(0x0B0003FD), bytes(8))
        if problem == "rejected":
            receive(Identifier(0x0B0F02FD), bytes(8))

    def on_sleep(_):
        if problem == "late":
            receive(Identifier(0x0B0002FD), bytes(8))

    dev.send.side_effect = on_send
    monkeypatch.setattr(transport, "time", SimpleNamespace(sleep=on_sleep))
    with pytest.raises(UpdateError):
        Target(session, 2)._require_ack(11, Receiver.uid)
    dev.send.assert_called_once()

"""Exclusive request/reply exchange over the Maker Arm SDK's USB backend."""

import queue
import time
from contextlib import contextmanager

from .protocol import UpdateError


class NoReply(UpdateError):
    """The receive deadline elapsed with no frame or transport fault."""


def sdk():
    try:
        from maker_arm.transport import gs_usb
    except ImportError as exc:
        raise UpdateError(
            "Install the hardware dependencies with python -m pip install '.[hardware]' from the project directory."
        ) from exc
    return gs_usb


def adapters():
    try:
        return sdk().list_adapters()
    except Exception as exc:
        raise UpdateError(f"USB enumeration failed: {exc}") from exc


class Session:
    def __init__(self, bus, timeout=2.0, *, retry_start=False):
        self.bus = bus
        self.timeout = timeout
        self.retry_start = retry_start
        self.start_repeated = False
        self.inbox = queue.Queue(maxsize=8)
        self.overflow = False
        bus.set_recv_callback(self._receive)

    def _receive(self, ident, data):
        try:
            self.inbox.put_nowait((ident, bytes(data)))
        except queue.Full:
            self.overflow = True

    def healthy(self):
        if (
            self.bus.error
            or self.bus.error_frames
            or self.bus.rx_overflows
            or self.overflow
        ):
            raise UpdateError("CAN/USB error or receive overflow")
        if not self.inbox.empty():
            raise UpdateError(
                "Unexpected bus traffic or duplicate reply. Use an isolated motor."
            )

    def exchange(self, identifier, data):
        try:
            return self._exchange(identifier, data, extended=True)
        except NoReply:
            if (
                not self.retry_start
                or self.start_repeated
                or not 0x0B00FD01 <= identifier <= 0x0B00FD7F
                or len(data) != 8
                or data in (bytes(8), b"\xff" * 8)
            ):
                raise
        time.sleep(0.05)
        self.healthy()
        if self.bus._pending:
            raise UpdateError("Missing USB transmit acknowledgement")
        self.start_repeated = True
        return self._exchange(identifier, data, extended=True)

    def exchange_mit(self, identifier, data):
        return self._exchange(identifier, data, extended=False)

    def _exchange(self, identifier, data, *, extended):
        self.healthy()
        try:
            self.bus.send(identifier, data, extended=extended)
        except Exception as exc:
            raise UpdateError(f"CAN send failed: {exc}") from exc
        try:
            ident, reply = self.inbox.get(timeout=self.timeout)
        except queue.Empty as exc:
            self.healthy()
            raise NoReply(
                f"No reply to {identifier:#x}. Check protocol, ID and adapter."
            ) from exc
        if getattr(ident, "extended", False) != extended:
            raise UpdateError("Unexpected CAN frame format")
        # Success ACKs have no sequence number. Leave a gap for duplicate responses.
        time.sleep(0.001)
        self.healthy()
        return int(ident), reply


@contextmanager
def connect(serial, *, retry_start=False):
    if not serial or serial.strip() != serial or ":" in serial:
        raise UpdateError("Specify the exact USB serial, without a prefix")
    if sum(a["serial"] == serial for a in adapters()) != 1:
        raise UpdateError("Expected a single adapter matching the exact serial")
    bus = sdk().GsUsbBackend(port=f"gs_usb:{serial}", bitrate=1_000_000)
    link = Session(bus, retry_start=retry_start)
    try:
        bus.open()
    except Exception as exc:
        raise UpdateError(f"Opening the selected CAN adapter failed: {exc}") from exc
    try:
        time.sleep(0.3)
        link.healthy()
        yield link
        link.healthy()
    finally:
        bus.close()

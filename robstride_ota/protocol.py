"""RobStride classic CAN updater and targeted protocol transitions."""

import hashlib
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

HOST = 0xFD
MAX_BYTES = 0x80000
MAX_REWINDS = 3
PARAMETERS = {
    0x7005: "run_mode",
    0x700B: "torque_limit",
    0x7010: "current_kp",
    0x7011: "current_ki",
    0x7014: "current_filter",
    0x7018: "current_limit",
    0x7021: "speed_filter",
    0x7028: "can_timeout",
}


class UpdateError(Exception):
    """The current operation cannot continue."""


@dataclass(frozen=True)
class Image:
    data: bytes
    version: str

    @classmethod
    def load(cls, path: Path) -> "Image":
        match = re.fullmatch(r"rs10_(0\.10\.[0-9]{1,3}\.[0-9]{1,3})\.bin", path.name)
        if not match or any(int(v) > 255 for v in match[1].split(".")):
            raise UpdateError("Expected an RS10 filename like rs10_0.10.0.7.bin")
        if not path.is_file():
            raise UpdateError("Firmware must be a regular file")
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if not 0x850 < len(data) <= MAX_BYTES:
            raise UpdateError("Undersized or oversized firmware")
        # The supplied classic CAN RS10 build carries two version fields.
        if (
            data[0x800:0x810].split(b"\0")[0] != match[1].encode()
            or data[0x810:0x815] != b"V" + bytes(map(int, match[1].split(".")))
            or data[0x840:0x850].split(b"\0")[0] != b"Lingzu_motor"
        ):
            raise UpdateError("Unknown firmware layout or conflicting embedded version")
        return cls(data, match[1])

    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest()

    @property
    def packets(self):
        return (len(self.data) + 7) // 8

    def describe(self):
        return {
            "version": self.version,
            "bytes": len(self.data),
            "packets": self.packets,
            "sha256": self.sha256,
        }


class Link(Protocol):
    def exchange(self, identifier: int, data: bytes) -> tuple[int, bytes]: ...


class MitLink(Protocol):
    def exchange_mit(self, identifier: int, data: bytes) -> tuple[int, bytes]: ...


def checked_uid(data: bytes) -> str:
    if len(data) != 8 or data in (bytes(8), b"\xff" * 8):
        raise UpdateError("Invalid MCU identity")
    return data.hex()


def stage_private(link: MitLink, motor: int) -> str:
    """MIT command 8. Caller must verify disabled state before this persistent change."""
    if not 1 <= motor <= 127:
        raise UpdateError("CAN ID must be 1–127")
    reply, data = link.exchange_mit(motor, bytes.fromhex("ff ff ff ff ff ff 00 fd"))
    if reply != motor:
        raise UpdateError("Expected an MCU identity on the target motor ID")
    return checked_uid(data)


class Target:
    def __init__(self, link: Link, motor: int):
        if not 1 <= motor <= 127:
            raise UpdateError("CAN ID must be 1–127")
        self.link = link
        self.motor = motor

    def request(self, kind, payload=bytes(8), field=HOST, response=None):
        ident = (kind << 24) | (field << 8) | self.motor
        reply, data = self.link.exchange(ident, payload)
        expected = kind if response is None else response
        dest = 0xFE if expected == 0 else HOST
        if (
            len(data) != 8
            or reply >> 24 != expected
            or (reply & 0xFFFF) != (self.motor << 8 | dest)
        ):
            raise UpdateError(
                f"Unexpected reply to type {kind} for motor {self.motor}: {reply:#x}, {len(data)} bytes"
            )
        return (reply >> 16) & 0xFF, data

    def uid(self):
        status, uid = self.request(0)
        if status:
            raise UpdateError("Invalid MCU identity")
        return checked_uid(uid)

    def stage_mit(self, expected_uid: str):
        """Private type 25. Effective after power cycling the disabled motor."""
        if self.uid() != expected_uid:
            raise UpdateError("MCU identity mismatch before MIT switch")
        status, uid = self.request(
            25, bytes.fromhex("01 02 03 04 05 06 02 00"), response=0
        )
        if status or checked_uid(uid) != expected_uid:
            raise UpdateError("Unexpected MIT switch acknowledgement")

    def snapshot(self, expected_uid):
        if self.uid() != expected_uid:
            raise UpdateError("MCU identity mismatch")
        # This version query shares the private protocol's STOP opcode.
        flags, payload = self.request(4, b"\x00\xc4" + bytes(6), response=2)
        if flags or payload[:3] != b"\x00\xc4\x56" or payload[3:5] != bytes((0, 10)):
            raise UpdateError(
                "Expected a fault-free, disabled RS10 family version reply"
            )
        params = {}
        for register, name in PARAMETERS.items():
            req = struct.pack("<H6x", register)
            status, data = self.request(17, req)
            if status or data[:4] != req[:4]:
                raise UpdateError(f"Cannot read {name}")
            params[name] = data[4:].hex()
        if self.uid() != expected_uid:
            raise UpdateError("MCU changed during snapshot")
        return {
            "motor": self.motor,
            "uid": expected_uid,
            "version": ".".join(map(str, payload[3:7])),
            "registers_le_hex": params,
        }

    def transfer(self, image: Image, uid: str, progress: Callable[[int, int], None]):
        if not 1 <= len(image.data) <= MAX_BYTES:
            raise UpdateError(
                "Firmware is empty or exceeds the 16-bit packet index range"
            )
        if self.uid() != uid:
            raise UpdateError("MCU changed before transfer")
        stage = "start"
        try:
            self._require_ack(11, bytes.fromhex(uid))
            stage = "image description"
            self._require_ack(12, struct.pack("<II", len(image.data), image.packets))
            index = rewinds = 0
            while index < image.packets:
                stage = f"packet {index} of {image.packets}"
                block = image.data[index * 8 : index * 8 + 8].ljust(8, b"\xff")
                status, data = self.request(13, block, index)
                if status == 0:
                    index += 1
                    progress(index, image.packets)
                elif status in (0x0F, 0xF0):
                    # The two vendor documents disagree about the failure nibble.
                    requested = int.from_bytes(data[:2], "little")
                    rewinds += 1
                    if requested > index or rewinds > MAX_REWINDS:
                        raise UpdateError(f"Refused resume at packet {requested}")
                    index = requested
                else:
                    raise UpdateError(f"Unknown data status {status:#x}")
            stage = "end"
            self._require_ack(14, struct.pack("<I4x", image.packets), 0)
        except (Exception, KeyboardInterrupt) as exc:
            raise UpdateError(
                f"Transfer interrupted during {stage}. Motor state unknown. Do not enable or blindly retry. {exc}"
            ) from exc

    def _require_ack(self, kind, data, field=HOST):
        status, _ = self.request(kind, data, field)
        if status:
            raise UpdateError(f"Motor rejected type {kind} with status {status:#x}")

"""A single virtual receiver with its own packet counter and reconstructed image."""

import struct

from .protocol import UpdateError


class Receiver:
    uid = bytes.fromhex("0102030405060708")

    def __init__(self, motor=2, reject_once=None):
        self.motor = motor
        self.reject_once = reject_once
        self.stage = 11
        self.received = bytearray()
        self.frames = 0

    def exchange(self, identifier, data):
        self.frames += 1
        kind = identifier >> 24
        field = (identifier >> 8) & 65535
        if identifier & 255 != self.motor or len(data) != 8:
            raise UpdateError("Bad request")
        if kind == 0 and field == 253 and data == bytes(8):
            return self.motor << 8 | 254, self.uid
        if kind != self.stage:
            raise UpdateError("Unexpected transfer phase")
        reply = (kind << 24) | (self.motor << 8) | 253
        if kind == 11 and field == 253 and data == self.uid:
            self.stage = 12
        elif kind == 12 and field == 253:
            self.size, self.count = struct.unpack("<II", data)
            if self.count != (self.size + 7) // 8:
                raise UpdateError("Inconsistent size")
            self.stage = 13
        elif kind == 13 and field == len(self.received) // 8:
            if self.reject_once == field:
                self.reject_once = None
                return reply | 0xF00000, struct.pack("<H6x", field)
            self.received.extend(data)
            if len(self.received) == self.count * 8:
                self.stage = 14
        elif kind == 14 and field == 0 and data == struct.pack("<I4x", self.count):
            if any(b != 255 for b in self.received[self.size :]):
                raise UpdateError("Bad padding")
            self.stage = None
        else:
            raise UpdateError("Invalid frame fields")
        return reply, bytes(8)

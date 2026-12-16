"""UART32 wire format used by the existing Mega decoder."""

import binascii
import struct
from dataclasses import dataclass

from .packet import ZERO_USER
from .report import Controls, NEUTRAL

UDP_TIMEOUT_MS = 1500
NO_TRANSPORT = 65535
BODY = struct.Struct("<BBHI6B32s")


@dataclass(frozen=True, slots=True)
class Frame:
    udp_age_ms: int = NO_TRANSPORT
    connected: bool = False
    controls_valid: bool = False
    user_valid: bool = False
    controls: Controls = NEUTRAL
    user: bytes = ZERO_USER

    def normalized(self) -> "Frame":
        fresh = self.udp_age_ms < UDP_TIMEOUT_MS
        connected = fresh and self.connected
        controls_valid = connected and self.controls_valid
        user_valid = fresh and self.user_valid
        controls = (Controls(self.controls.buttons & 0x3FFFF, self.controls.axes)
                    if controls_valid else NEUTRAL)
        return Frame(self.udp_age_ms, connected, controls_valid, user_valid,
                     controls, self.user if user_valid else ZERO_USER)


def crc16(data: bytes) -> int:
    return binascii.crc_hqx(data, 0xFFFF)


def encode(frame: Frame) -> bytes:
    frame = frame.normalized()
    flags = frame.connected | (frame.controls_valid << 1) | (frame.user_valid << 2)
    body = BODY.pack(1, flags, frame.udp_age_ms, frame.controls.buttons,
                     *frame.controls.axes, frame.user)
    raw = body + struct.pack("<H", crc16(body))
    # 48 decoded bytes cannot produce a COBS block of length 255.
    return b"".join(bytes((len(run) + 1,)) + run for run in raw.split(b"\0")) + b"\0"

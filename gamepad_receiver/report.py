"""M5 XInput and assumed PS4 report profiles in UART button order."""

import struct
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Controls:
    buttons: int = 0
    axes: tuple = (128, 128, 128, 128, 0, 0)


NEUTRAL = Controls()
PS4_BUTTON_BITS = (8, 9, 0, 1, 2, 3, 12, 13, 4, 5, 6, 7, 10, 11)
HAT_MASK = (1, 9, 8, 10, 2, 6, 4, 5, 0)


def _axis(value, invert):
    # Divide magnitudes first to reproduce C++ truncation toward zero.
    if invert:
        return 128 + (-value * 127 // 32768) if value < 0 else 128 - value * 128 // 32767
    return 128 - (-value * 128 // 32768) if value < 0 else 128 + value * 127 // 32767


def xinput_fields(raw):
    if not 14 <= len(raw) <= 32:
        return None
    for offset in range(min(3, len(raw) - 13)):
        if raw[offset] == 0 and 14 <= raw[offset + 1] <= 32:
            break
    else:
        return None
    return struct.unpack_from("<BBBBhhhh", raw, offset + 2)


def _xinput(raw):
    fields = xinput_fields(raw)
    if fields is None:
        return None
    low, high, lt, rt, lx, ly, rx, ry = fields
    button_states = (low & 0x20, low & 0x10, high & 0x40, high & 0x10,
                     high & 0x20, high & 0x80, high & 0x04, False,
                     high & 1, high & 2, lt, rt, low & 0x40, low & 0x80)
    buttons = (low & 15) | sum(bool(value) << bit
                              for bit, value in enumerate(button_states, 4))
    return Controls(buttons, (_axis(lx, False), _axis(ly, True),
                              _axis(rx, False), _axis(ry, True), lt, rt))


def _hid(raw):
    if len(raw) < 10 or raw[0] != 1 or raw[5] & 15 > 8:
        return None
    source = (raw[5] >> 4) | (raw[6] << 4) | ((raw[7] & 3) << 12)
    buttons = HAT_MASK[raw[5] & 15] | sum(
        ((source >> index) & 1) << bit for bit, index in enumerate(PS4_BUTTON_BITS, 4))
    return Controls(buttons, (*raw[1:5], *raw[8:10]))


def decode(protocol: str, raw: bytes) -> Controls | None:
    if protocol == "xinput":
        return _xinput(raw)
    if protocol == "hid":
        return _hid(raw)
    return None

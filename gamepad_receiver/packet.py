"""Strict v3 grammar from the M5 Receiver's GamepadPacket.h."""

import json
import re
import struct
from dataclasses import dataclass

UINT32_MAX = 0xFFFFFFFF
MAX_DATAGRAM = 768
ZERO_USER = bytes(32)
KEYS = set("v type seq ms connected protocol vid pid addr ep raw reports dropped "
           "user_valid user_age_ms user_raw".split())
HEX = re.compile(r"[0-9a-fA-F]*")


@dataclass(frozen=True, slots=True)
class Packet:
    type: str
    seq: int
    ms: int
    connected: bool
    protocol: str
    vid: int
    pid: int
    addr: int
    ep: int
    raw: bytes
    reports: int
    dropped: int
    user_valid: bool
    user_age_ms: int
    user_raw: bytes

    @property
    def identity(self):
        return self.connected, self.protocol, self.vid, self.pid, self.addr


def _unique_object(pairs):
    fields = {}
    for name, value in pairs:
        if name not in KEYS or name in fields:
            raise ValueError("unknown or repeated key")
        fields[name] = value
    return fields


def _unsigned_integer(value):
    if value.startswith("-"):
        raise ValueError("signed integer")
    return int(value)


def _invalid_number(value):
    raise ValueError(f"not an unsigned integer: {value}")


def _hex(value, minimum, maximum):
    if (type(value) is not str or not minimum <= len(value) <= maximum
            or len(value) % 2 or not HEX.fullmatch(value)):
        raise ValueError("invalid HEX field")
    return bytes.fromhex(value)


def parse(data: bytes) -> Packet:
    if not 1 <= len(data) <= MAX_DATAGRAM or b"\\" in data:
        raise ValueError("invalid datagram length or escape")
    fields = json.loads(data.decode("ascii"), object_pairs_hook=_unique_object,
                        parse_int=_unsigned_integer, parse_float=_invalid_number,
                        parse_constant=_invalid_number)
    if not isinstance(fields, dict) or fields.keys() != KEYS:
        raise ValueError("missing fields")
    for name, maximum in (("v", 3), ("seq", UINT32_MAX), ("ms", UINT32_MAX),
                          ("reports", UINT32_MAX), ("dropped", UINT32_MAX),
                          ("addr", 127), ("ep", 15), ("user_age_ms", UINT32_MAX)):
        if type(fields[name]) is not int or not 0 <= fields[name] <= maximum:
            raise ValueError(f"invalid {name}")
    if fields.pop("v") != 3 or fields["type"] not in ("input", "status"):
        raise ValueError("unsupported version or type")
    if fields["protocol"] not in ("none", "hid", "xinput"):
        raise ValueError("invalid protocol")
    if type(fields["connected"]) is not bool or type(fields["user_valid"]) is not bool:
        raise ValueError("expected boolean flags")
    for name in ("vid", "pid"):
        fields[name] = int.from_bytes(_hex(fields[name], 4, 4), "big")
    fields["raw"] = _hex(fields["raw"], 0, 128)
    fields["user_raw"] = _hex(fields["user_raw"], 64, 64)
    packet = Packet(**fields)
    if packet.connected:
        if not packet.addr or packet.protocol == "none":
            raise ValueError("missing connected identity")
    elif packet.addr or packet.vid or packet.pid or packet.protocol != "none":
        raise ValueError("identity set while disconnected")
    if packet.type == "input":
        if not (packet.connected and packet.ep and packet.raw):
            raise ValueError("incomplete input")
    elif packet.ep or packet.raw:
        raise ValueError("input fields in status")
    if not packet.user_valid and (packet.user_age_ms != UINT32_MAX
                                  or packet.user_raw != ZERO_USER):
        raise ValueError("noncanonical invalid USER")
    return packet


def ack(packet: Packet) -> bytes:
    return struct.pack("!8sII", b"GPACK001", packet.seq, packet.ms)


def forward(current: int, previous: int) -> bool:
    return 0 < ((current - previous) & UINT32_MAX) < 0x80000000

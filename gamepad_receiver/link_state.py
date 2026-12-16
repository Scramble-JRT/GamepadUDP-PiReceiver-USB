"""Pure ReceiverState transitions driven by local monotonic milliseconds."""

from collections import Counter

from .packet import Packet, UINT32_MAX, ZERO_USER, forward
from .report import NEUTRAL, decode
from .uart_frame import Frame, NO_TRANSPORT

TRANSPORT_MS = 2000
CONTROL_FRESH_MS = 1000
USER_FRESH_MS = 1000


class LinkState:
    def __init__(self):
        self.link = False
        self.packet = None
        self.last_packet = None
        self.counts = Counter()
        self.recovering = False
        self.expire()

    def _clear_inputs(self):
        self._unknown()
        self.raw = b""
        self.raw_endpoint = 0
        self.endpoint = 0
        self.last_input = None
        self.last_decode = None

    def _unknown(self):
        self.controls = NEUTRAL
        self.awaiting_input = True

    def invalidate_for_recovery(self):
        # Preserve the session watermark, last acceptance and endpoint lock.
        self.active = False
        self.recovering = True
        self._unknown()
        self.raw = b""
        self.raw_endpoint = 0
        self.last_input = self.last_decode = None

    def expire(self):
        self.sequence_tracked = False
        self.active = False
        self.identity = (False, "none", 0, 0, 0)
        self._clear_inputs()

    def set_link(self, up: bool, now: int):
        self.link = up
        self.tick(now)

    def tick(self, now: int):
        if not self.link or (self.sequence_tracked and now - self.last_packet >= TRANSPORT_MS):
            self.expire()
        elif (self.identity[1] == "hid" and not self.awaiting_input
              and now - self.last_decode >= CONTROL_FRESH_MS):
            self._unknown()

    def accept(self, packet: Packet, now: int) -> bool:
        self.tick(now)
        if not self.link or (self.sequence_tracked and not forward(packet.seq, self.packet.seq)):
            self.counts["old" if self.link else "link_drop"] += 1
            return False

        same_identity = packet.identity == self.identity
        unobserved_input = (self.active and same_identity
                            and forward(packet.reports, self.packet.reports))
        if not same_identity:
            self._clear_inputs()
        self.identity = packet.identity
        self.packet = packet
        self.last_packet = now
        self.sequence_tracked = True
        self.active = True
        self.counts["rx"] += 1
        self.counts[packet.type] += 1

        if packet.type == "status":
            if not packet.connected:
                self._clear_inputs()
            elif unobserved_input:
                self._unknown()
            return True

        self.raw, self.raw_endpoint, self.last_input = packet.raw, packet.ep, now
        controls = decode(packet.protocol, packet.raw) if self.endpoint in (0, packet.ep) else None
        if controls is None:
            self.counts["rej"] += 1
            self._unknown()
        else:
            self.endpoint = packet.ep
            self.controls = controls
            self.awaiting_input = False
            self.recovering = False
            self.last_decode = now
            self.counts["dec"] += 1
        return True

    def _user_age(self, now):
        if not self.active or not self.packet.user_valid:
            return None
        return min(UINT32_MAX, self.packet.user_age_ms + now - self.last_packet)

    def _controls_valid(self, now):
        return (self.active and self.identity[0] and not self.awaiting_input
                and (self.identity[1] == "xinput" or now - self.last_decode < CONTROL_FRESH_MS))

    def frame(self, now: int) -> Frame:
        self.tick(now)
        user_age = self._user_age(now)
        user_valid = user_age is not None and user_age < USER_FRESH_MS
        return Frame(now - self.last_packet if self.active else NO_TRANSPORT,
                     self.identity[0], self._controls_valid(now), user_valid,
                     self.controls, self.packet.user_raw if user_valid else ZERO_USER).normalized()

    def snapshot(self, now: int, frame: Frame):
        connected, protocol, vid, pid, addr = self.identity
        input_age = None if self.last_input is None else now - self.last_input
        decode_age = None if self.last_decode is None else now - self.last_decode
        user_age = self._user_age(now)
        pad = "UNKNOWN"
        if self.active:
            if not connected:
                pad = "OFF"
            elif decode_age is None:
                pad = "WAIT INPUT"
            elif protocol == "hid" and decode_age >= CONTROL_FRESH_MS:
                pad = "HID STALE"
            elif self.awaiting_input:
                pad = "WAIT INPUT"
            elif decode_age < CONTROL_FRESH_MS:
                pad = "LIVE"
            else:
                pad = "LAST"
        udp = "WAIT" if self.packet is None else "TIMEOUT"
        if self.active:
            udp = "OK"
        elif self.sequence_tracked:
            udp = "RECOVERY"
        return {
            "lan": "UP" if self.link else "DOWN",
            "udp": udp,
            "pad": pad, "protocol": protocol, "vid": f"{vid:04X}", "pid": f"{pid:04X}",
            "address": addr, "ep": self.endpoint, "raw_ep": self.raw_endpoint,
            "udp_age_ms": None if self.last_packet is None else now - self.last_packet,
            "input_age_ms": input_age, "decode_age_ms": decode_age,
            "seq": self.packet.seq if self.active else None,
            "sender_ms": self.packet.ms if self.active else None,
            "reports": self.packet.reports if self.active else None,
            "dropped": self.packet.dropped if self.active else None,
            "buttons": self.controls.buttons if frame.controls_valid else None,
            "axes": self.controls.axes if frame.controls_valid else None,
            "raw": self.raw.hex(" ").upper(), "raw_current": frame.controls_valid,
            "user": (self.packet.user_raw if user_age is not None else ZERO_USER).hex(" ").upper(),
            "user_age_ms": user_age,
            "user_status": ("VALID" if frame.user_valid else
                            "STALE" if user_age is not None else "WAIT"),
            "counters": dict(self.counts),
        }

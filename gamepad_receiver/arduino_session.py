"""One ArduinoReady session. No console or pad permissions."""
import select

from .headless import PtySink
from .service import udp_socket
from .uart_transport import UsbSink
from .report import NEUTRAL, xinput_fields
from .usb_session import Halt, INPUT_MS, Inputs, UsbSession

ARDUINO_READY = b"ArduinoReady 1\r\n"
LIMIT_NS = INPUT_MS * 1_000_000


class NeutralInputs(Inputs):
    last_input_ns = None

    def check_age(self, now_ns):
        if self.last_input_ns is not None and not 0 <= now_ns - self.last_input_ns < LIMIT_NS:
            raise Halt("input expired")

    def accept_ns(self, packet, arrival_ns):
        accepted = super().accept(packet, arrival_ns // 1_000_000, arrival_ns=arrival_ns)
        if packet.type == "input":
            self.last_input_ns = arrival_ns
            self.neutral_input = (self.controls == NEUTRAL and not packet.user_valid and
                                  (packet.protocol != "xinput" or not any(xinput_fields(self.raw))))
        return accepted

    def permitted(self):
        return super().permitted() and self.neutral_input and not self.packet.user_valid


class ArduinoSession(UsbSession):
    inputs = NeutralInputs
    ready_line = ARDUINO_READY

    def __init__(self, config, udp, transmitter, *, verify_neutral=False, **kwargs):
        if udp is not None:
            raise Halt("ArduinoReady requires a new socket")
        simulated = config.interface == "lo" and isinstance(transmitter.sink, PtySink)
        wired = (config.interface != "lo" and config.uart_transport == "usb"
                 and type(transmitter.sink) is UsbSink and verify_neutral)
        if not (simulated or wired):
            raise Halt("receiver or transport mismatch")
        self.verify_neutral = verify_neutral
        self.events = {}
        super().__init__(config, None, transmitter, control=None, **kwargs)

    def run(self, stop):
        try:
            super().run(stop)
        finally:
            if self.udp is not None:
                self.udp.close()

    def _ready(self):
        # Exact line matched on this session. Do not inherit a pre-READY queue.
        now = self.clock()
        if self.phase != "WAIT READY" or self.udp is not None or now >= self.deadline:
            raise Halt("invalid readiness or timeout")
        if self.stop.is_set() or select.select([self.fd], [], [], 0)[0]:
            raise Halt("cancelled or repeated readiness")
        self.events["ready_ns"] = now
        self.deadline = now + 10_000_000_000
        self.udp = udp_socket(self.config)
        before = self.clock()
        self.cutoff = self.wall_clock()
        after = self.clock()
        self.events["bound_ns"] = before
        if after - before > 1_000_000:
            raise Halt("ambiguous bind time")
        self.previous_offset = self.cutoff - (before + after) // 2
        self.recovery_after_ns = after
        self.state = self.inputs(None)
        self._update_link(after)
        if not self.state.link:
            raise Halt("link down")
        self.phase = "WAIT INPUT"

    def _rx_timestamp(self, ancillary, flags):
        if "first_rx_ns" not in self.events:
            self.events["first_rx_ns"] = self.clock()
        # The first overflow count is relative to zero on the new socket.
        arrival = super()._rx_timestamp(ancillary, flags)
        if self.overflow:
            raise Halt("kernel drop on new socket")
        if arrival <= self.recovery_after_ns:
            raise Halt("input not strictly after bind")
        return arrival

    def _accept(self, packet, arrival):
        if packet.dropped:
            raise Halt("sender drop counter nonzero")
        if self.verify_neutral and (packet.protocol != "xinput" or packet.user_valid):
            raise Halt("neutral XInput required")
        ok = self.state.accept_ns(packet, arrival)
        if self.verify_neutral and packet.type == "input" and not self.state.permitted():
            raise Halt("non-neutral verification input")
        return ok

    def _guard(self):
        super()._guard()
        if self.tx.success == 0 and self.clock() >= self.deadline:
            raise Halt("neutral timeout")
        if self.verify_neutral and not self.state.permitted():
            raise Halt("non-neutral output")

    def _timeout(self, now, due):
        wait = super()._timeout(now, due)
        last = getattr(self.state, "last_input_ns", None)
        return wait if last is None else min(wait, max(0, last + LIMIT_NS - now) / 1e9)

    def _output_status(self, state):
        super()._output_status(state)
        state["network"] = dict(state["network"], udp_bound=(
            self.udp is not None and self.phase != "STOPPED"))
        state["receiver"] = dict(self.events, neutral_only=self.verify_neutral,
                                 kernel_drop=self.overflow)
        if self.phase == "STOPPED":
            status = ("送信停止", self.recovery_reason or "終了要求")
        elif self.phase == "WAIT READY":
            status = ("準備待ち", "通知待ち")
        elif self.tx.success == 0:
            status = ("準備待ち", "新着中立待ち")
        else:
            status = ("通信中", "全長write成功")
        state["communication"] = dict(zip(("state", "reason"), status))

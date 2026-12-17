"""One receiver-ready handshake and one consent per USB session."""
import os
import secrets
import select
import socket
import sys
from time import time_ns

from .link_state import LinkState
from .packet import forward, parse
from .service import CONTROL_SIZE, MAX_DATAGRAM, SO_TIMESTAMPNS, TIMESPEC, Service
from .uart_transport import PERIOD_NS, WATCHDOG_NS, clock_ns

READY = b"READY UART32 1\r\n"
INPUT_MS = 100


class Halt(ValueError):
    pass


class StopRequested(Halt):
    """Orderly shutdown during a guarded transmit step."""


class Inputs(LinkState):
    def __init__(self, watermark):
        super().__init__()
        self.previous = None
        self.watermark = watermark
        self.counts.update(queue_events=0, queue_drop=0, kernel_drop=0, uart_gap=0)
        self.input_seq = None

    def permitted(self):
        return self.last_decode is not None

    def check_age(self, now_ns):
        if self.last_decode is not None and not 0 <= now_ns // 1_000_000 - self.last_decode < INPUT_MS:
            raise Halt("input expired")

    def accept(self, packet, now, *, arrival_ns=None):
        prev = self.previous
        if prev is None:
            if self.watermark is not None and not forward(packet.seq, self.watermark):
                raise Halt("pre-start sequence")
        elif ((packet.seq - prev.seq) & 0xffffffff != 1 or
              packet.dropped != prev.dropped or packet.identity != prev.identity):
            raise Halt("input discontinuity")
        self.check_age(now * 1_000_000 if arrival_ns is None else arrival_ns)
        if not packet.connected or not super().accept(packet, now):
            raise Halt("invalid input")
        if packet.type == "input":
            if self.awaiting_input:
                raise Halt("decode failed")
            self.input_seq = packet.seq
        if self.input_seq is not None and self.awaiting_input:
            raise Halt("input lost")
        self.previous = packet
        return True


def stamp(anc, flags):
    values = [TIMESPEC.unpack(data) for level, kind, data in anc
              if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS
              and len(data) == TIMESPEC.size]
    if len(values) != 1 or flags & socket.MSG_CTRUNC:
        raise Halt("ambiguous receive time")
    seconds, ns = values[0]
    if not 0 <= ns < 10**9:
        raise Halt("invalid receive time")
    return seconds * 10**9 + ns


class UsbSession(Service):
    inputs = Inputs
    ready_line = READY

    def __init__(self, config, udp, transmitter, link=None, clock=clock_ns,
                 wall_clock=time_ns, control=0):
        if config.ack:
            raise Halt("USB requires ack=false")
        self.phase = "WAIT READY"
        self.control = control
        self.signals = [] if control is None else [control]
        self.fd = transmitter.sink.serial.fileno()
        self.stop = None
        self.last_sent = None
        self.max_lateness_ns = 0
        self.ticket = None
        self.notice = bytearray()
        self.deadline = clock() + 10_000_000_000
        super().__init__(config, udp, transmitter, link, clock, wall_clock)
        self.tx.sink.before_write = self._guard

    def _output_status(self, state):
        state["uart"].update(output=self.phase, tx_enabled=self.phase == "ACTIVE",
                             max_lateness_ns=self.max_lateness_ns)
        state["recovery"] = {"state": self.phase, "reason": self.recovery_reason}

    def _fence(self):
        # Linux SO_TIMESTAMPNS and wall_clock are both realtime. Preserve the
        # first new datagram, even when the producer never lets the queue empty.
        start = self.clock()
        self.cutoff = self.wall_clock()
        watermark = self.state.packet.seq if self.state.packet else None
        while True:
            if self.stop.is_set() or self.clock() - start >= 1_000_000_000:
                raise Halt("start cancelled or stale queue")
            try:
                _, anc, flags, _ = self.udp.recvmsg(MAX_DATAGRAM+1, CONTROL_SIZE,
                                                    socket.MSG_PEEK)
            except BlockingIOError:
                break
            if stamp(anc, flags) > self.cutoff:
                break
            data, _, _, peer = self.udp.recvmsg(MAX_DATAGRAM+1, CONTROL_SIZE)
            if peer == self.expected:
                seq = parse(data).seq
                if watermark is None or forward(seq, watermark):
                    watermark = seq
        self.state = self.inputs(watermark)
        self.discard = False
        self.recovery_after_ns = start
        self._update_link(start)
        if not self.state.link:
            raise Halt("link down")
        self.phase = "WAIT INPUT"
        self.deadline = start + 10_000_000_000

    def _rx_timestamp(self, ancillary, flags):
        arrival = super()._rx_timestamp(ancillary, flags)
        if self.phase in ("WAIT INPUT", "ACTIVE"):
            if arrival is None or stamp(ancillary, flags) <= self.cutoff:
                raise Halt("missing, stale or pre-start timestamp")
        return arrival

    def _check(self):
        if not self.state.link or self.discard:
            raise Halt("link or queue fault")
        bad = {k: v for k, v in self.state.counts.items()
               if v and k not in ("rx", "input", "status", "dec", "rx_latency_max_us")}
        if bad:
            raise Halt(str(bad))
        now = self.clock()
        self.state.check_age(now)
        if self.tx.last_ns is not None and now - self.tx.last_ns >= WATCHDOG_NS:
            raise Halt("UART gap")
        if self.state.last_decode is not None:
            ms = now // 1_000_000
            if not self.state.frame(ms).controls_valid:
                raise Halt("input expired")

        if self.stop.is_set():
            raise StopRequested("stop requested")

    def _guard(self):
        if (self.phase != "ACTIVE" or self.state.last_decode is None or
                self.state.input_seq == self.last_sent):
            raise Halt("output locked")
        if select.select([self.fd, *self.signals], [], [], 0)[0]:
            raise Halt("disconnect, receiver restart or console stop")
        self._check()

    def _prepare_frame(self, now):
        self._guard()
        return super()._prepare_frame(now)

    def _signals(self, ready):
        if self.control in ready:
            if self.phase != "WAIT START" or os.read(self.control, 128) != self.ticket:
                raise Halt("unexpected console input or stop")
            self.ticket = None
            self._fence()
        if self.fd in ready:
            if self.phase != "WAIT READY":
                raise Halt("disconnect or unexpected receiver data")
            data = os.read(self.fd, len(self.ready_line)+1)
            self.notice.extend(data)
            if not data or not self.ready_line.startswith(self.notice):
                raise Halt("unsupported receiver, disconnect or bad readiness")
            if self.notice == self.ready_line:
                self._ready()

    def _ready(self):
        self.phase = "WAIT START"
        self.ticket = ("START " + secrets.token_hex(4) + "\n").encode()
        self.deadline = self.clock() + 300_000_000_000
        print("Ready. Type", self.ticket.decode().strip(), flush=True)

    def _timeout(self, now, due):
        return .025 if due is None else max(0, (due-now)/1e9)

    def run(self, stop):
        if self.stop is not None:
            raise Halt("session already used")
        self.stop = stop
        due = None
        try:
            while not stop.is_set():
                now = self.clock()
                timeout = self._timeout(now, due)
                watch = [self.fd, *self.signals]
                if self.udp is not None:
                    watch.append(self.udp)
                ready = select.select(watch, [], [], timeout)[0]
                if stop.is_set():
                    break
                if self.phase != "ACTIVE" and self.clock() >= self.deadline:
                    raise Halt("timeout: " + self.phase)
                self._signals(ready)
                self._update_link(self.clock())
                if self.phase == "ACTIVE":
                    self._check()
                if self.udp in ready:
                    self._drain()
                if stop.is_set():
                    break
                now = self.clock()
                if self.phase in ("WAIT INPUT", "ACTIVE"):
                    self._check()
                    if self.phase == "WAIT INPUT" and self.state.permitted():
                        self.phase = "ACTIVE"
                        due = now
                    if due is not None and now >= due:
                        if self.state.input_seq != self.last_sent:
                            self.max_lateness_ns = max(self.max_lateness_ns, now - due)
                            self._send()
                            self.last_sent = self.state.input_seq
                        finished = self.clock()
                        self.tx.skip += (finished-due)//PERIOD_NS
                        due = finished + PERIOD_NS
                        self._check()
                now = self.clock()
                self._publish(now, self.state.frame(now//1_000_000))
        except StopRequested:
            return
        except (OSError, ValueError) as exc:
            self.recovery_reason = str(exc)
            raise
        finally:
            self.phase = "STOPPED"
            self.ticket = None
            self.state.invalidate_for_recovery()
            now = self.clock()
            self._publish(now, self.state.frame(now//1_000_000))
            print("USB stopped", self.snapshot["uart"], file=sys.stderr)

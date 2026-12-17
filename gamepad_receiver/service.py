"""Own the UDP socket, link state and UART scheduler in a single event loop."""

import select
import socket
import struct
from pathlib import Path
from time import time_ns

from .link_state import LinkState
from .packet import MAX_DATAGRAM, ack, parse
from .uart_transport import PERIOD_NS, WATCHDOG_NS, clock_ns

# Linux socket options from asm-generic/socket.h on 64-bit Raspberry Pi OS/Ubuntu.
SO_TIMESTAMPNS = getattr(socket, "SO_TIMESTAMPNS", 35)
SO_RXQ_OVFL = getattr(socket, "SO_RXQ_OVFL", 40)
TIMESPEC = struct.Struct("@ll")
OVERFLOW = struct.Struct("@I")
CONTROL_SIZE = socket.CMSG_SPACE(TIMESPEC.size) + socket.CMSG_SPACE(OVERFLOW.size)
MAX_BATCH = 16
MAX_QUEUE_NS = 4 * PERIOD_NS


def udp_socket(config):
    interface = Path("/sys/class/net") / config.interface
    if (interface / "wireless").exists() or (interface / "phy80211").exists():
        raise ValueError("UDP requires a wired interface or the explicit loopback profile")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, config.interface.encode() + b"\0")
        sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
        sock.bind((config.bind_ip, config.bind_port))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def carrier_reader(interface):
    if interface == "lo":
        return lambda: True
    path = Path("/sys/class/net") / interface / "carrier"

    def link_up():
        try:
            return path.read_bytes().strip() == b"1"
        except OSError:
            return False

    return link_up


class Service:
    def __init__(self, config, udp, transmitter, link=None, clock=clock_ns,
                 wall_clock=time_ns):
        self.config = config
        self.udp = udp
        self.tx = transmitter
        self.link = link if link is not None else carrier_reader(config.interface)
        self.clock, self.wall_clock = clock, wall_clock
        self.state = LinkState()
        self.state.counts.update(queue_events=0, queue_drop=0, kernel_drop=0, uart_gap=0)
        self.expected = (config.peer_ip, config.peer_port)
        self.network = {"bind": f"{config.bind_ip}:{config.bind_port}",
                        "expected": f"{config.peer_ip}:{config.peer_port}",
                        "interface": config.interface, "ack_enabled": config.ack}
        self.discard = False
        self.recovery_after_ns = None
        self.recovery_reason = None
        self.uart_gap_seen = False
        self.overflow = 0
        self.link_since = None
        self.previous_offset = None
        now = self.clock()
        self._update_link(now)
        self._publish(now, self.state.frame(now // 1_000_000))

    def _publish(self, now, frame):
        state = self.state.snapshot(now // 1_000_000, frame)
        recovery = "DRAINING" if self.discard else "WAIT INPUT" if self.state.recovering else "READY"
        state.update(network=self.network, uart=self.tx.snapshot(frame),
                     recovery={"state": recovery, "reason": self.recovery_reason},
                     sample_monotonic_ms=now / 1e6)
        state["uart"]["tx_enabled"] = False
        self._output_status(state)
        # Replace the whole snapshot. The HTTP thread only serializes completed snapshots.
        self.snapshot = state

    def _output_status(self, state):
        state["communication"] = {"state": "送信停止", "reason": "表示専用"}

    def _update_link(self, now):
        up = self.link()
        if up != self.state.link:
            self.link_since = now
            self.state.set_link(up, now // 1_000_000)

    def _inhibit(self, reason):
        self.state.invalidate_for_recovery()
        self.recovery_reason = reason
        self.discard = True

    def _backlog(self):
        self.state.counts["queue_events"] += 1
        reason = "UART GAP" if self.uart_gap_seen else "RX QUEUE"
        self._inhibit(reason)

    def _note_uart_gap(self):
        if not self.uart_gap_seen:
            self.state.counts["uart_gap"] += 1
            self.uart_gap_seen = True
        self._inhibit("UART GAP")

    def _check_uart_gap(self, now):
        if (not self.uart_gap_seen and self.tx.last_ns is not None
                and now - self.tx.last_ns >= WATCHDOG_NS):
            self._note_uart_gap()

    def _prepare_frame(self, now):
        self._check_uart_gap(now)
        return self.state.frame(now // 1_000_000)

    def _send(self):
        previous = self.tx.last_ns
        self.tx.send(self._prepare_frame)
        # A pause can first become observable after bytes were handed off.
        if (self.tx.last_ns - self.tx.write_started_ns >= WATCHDOG_NS or
                (not self.uart_gap_seen and previous is not None
                 and self.tx.last_ns - previous >= WATCHDOG_NS)):
            self._note_uart_gap()
        self.uart_gap_seen = False

    def _rx_timestamp(self, ancillary, flags):
        stamp = None
        for level, kind, data in ancillary:
            if level != socket.SOL_SOCKET:
                continue
            if kind == SO_TIMESTAMPNS and len(data) == TIMESPEC.size:
                seconds, nanoseconds = TIMESPEC.unpack(data)
                stamp = seconds * 1_000_000_000 + nanoseconds
            elif kind == SO_RXQ_OVFL and len(data) == OVERFLOW.size:
                dropped, = OVERFLOW.unpack(data)
                if dropped != self.overflow:
                    self.state.counts["kernel_drop"] += (dropped - self.overflow) & 0xFFFFFFFF
                    self.overflow = dropped
                    self._backlog()

        # Only the receive timestamp uses realtime. Convert it immediately to
        # monotonic time and invalidate queued samples across clock steps.
        before = self.clock()
        wall = self.wall_clock()
        now = self.clock()
        offset = wall - (before + now) // 2
        stepped = self.previous_offset is not None and abs(offset - self.previous_offset) > 1_000_000
        self.previous_offset = offset
        age = None if stamp is None else wall - stamp
        if (age is None or not -1_000_000 <= age < MAX_QUEUE_NS
                or now - before > 1_000_000 or stepped or flags & socket.MSG_CTRUNC):
            self._backlog()
            return None
        latency = max(0, age)
        counts = self.state.counts
        counts["rx_latency_max_us"] = max(counts["rx_latency_max_us"], latency // 1000)
        return (before + now) // 2 - latency

    def _accept(self, packet, arrival):
        return self.state.accept(packet, arrival // 1_000_000)

    def _drain(self):
        replies = []
        for _ in range(MAX_BATCH):
            try:
                data, control, flags, source = self.udp.recvmsg(MAX_DATAGRAM + 1, CONTROL_SIZE)
            except BlockingIOError:
                empty_at = self.clock()
                self._check_uart_gap(empty_at)
                if self.discard:
                    # A datagram enqueued around EAGAIN must be strictly newer.
                    self.recovery_after_ns = empty_at
                    self.discard = False
                break
            counts = self.state.counts
            arrival = self._rx_timestamp(control, flags)
            self._check_uart_gap(self.clock())
            if source != self.expected:
                counts["src"] += 1
                continue
            if (arrival is None or self.discard or not self.state.link
                    or arrival < self.link_since or
                    (self.recovery_after_ns is not None and arrival <= self.recovery_after_ns)):
                counts["queue_drop" if self.state.link else "link_drop"] += 1
                continue
            try:
                packet = parse(data)
            except ValueError:
                counts["bad"] += 1
                continue
            accepted_at = arrival // 1_000_000
            if self.state.sequence_tracked and accepted_at < self.state.last_packet:
                self._backlog()
                counts["queue_drop"] += 1
                continue
            if self._accept(packet, arrival) and packet.type == "status" and self.config.ack:
                replies.append(ack(packet))
        else:
            self._backlog()

        self._check_uart_gap(self.clock())
        if not self.state.active:
            return
        for reply in replies:
            try:
                self.udp.sendto(reply, self.expected)
            except OSError:
                self.state.counts["ack_error"] += 1
            else:
                self.state.counts["ack_sent"] += 1

    def run(self, stop):
        deadline = self.clock()
        while not stop.is_set():
            seconds = max(0, deadline - self.clock()) / 1e9
            readable, _, _ = select.select([self.udp], [], [], seconds)
            if stop.is_set():
                break
            now = self.clock()
            self._update_link(now)
            self._check_uart_gap(now)
            if readable or self.discard:
                self._drain()
            if stop.is_set():
                break
            now = self.clock()
            if now < deadline:
                continue
            self._update_link(now)
            try:
                self._send()
            finally:
                finished = self.clock()
                self.tx.skip += (finished - deadline) // PERIOD_NS
                # Schedule from this attempt, so a late write never triggers a burst.
                deadline = finished + PERIOD_NS
                self._publish(finished, self.state.frame(finished // 1_000_000))

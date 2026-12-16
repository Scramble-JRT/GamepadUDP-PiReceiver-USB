"""Gate A P1 regressions with synthetic loopback UDP and an in-memory UART."""

import socket
import threading
import time
import unittest
from unittest.mock import patch

from gamepad_receiver.config import Config
from gamepad_receiver.report import NEUTRAL
from gamepad_receiver.service import (MAX_BATCH, OVERFLOW, SO_RXQ_OVFL, SO_TIMESTAMPNS,
                                      TIMESPEC, Service, udp_socket)
from gamepad_receiver.uart_frame import encode
from gamepad_receiver.uart_transport import MemorySink, Transmitter
from support import ROOT, loop_config, oracle, packet, peer_socket, xinput
from test_service import RunningReceiver, until


class P1Reproductions(unittest.TestCase):
    def test_p1_01_backlog_replay(self):
        with peer_socket() as peer:
            config = loop_config(peer.getsockname()[1])
            destination = (config.bind_ip, config.bind_port)
            with udp_socket(config) as udp:
                app = Service(config, udp, Transmitter(MemorySink(), "SIMULATION"))

                def receive(seq, pressed=False):
                    peer.sendto(packet(seq=seq, reports=seq, raw=xinput(high=0x10 if pressed else 0)),
                                destination)

                def frame():
                    return app.state.frame(app.clock() // 1_000_000)

                receive(100, pressed=True)
                app._drain()
                self.assertTrue(frame().controls_valid)
                self.assertEqual(frame().controls.buttons, 128)
                receive(101)
                app._drain()
                self.assertTrue(frame().controls_valid)
                self.assertEqual(frame().controls.buttons, 0)
                for seq in range(102, 102 + MAX_BATCH):
                    receive(seq)
                app._drain()
                self.assertTrue(app.discard)
                self.assertFalse(frame().controls_valid)
                app._drain()
                self.assertFalse(app.discard)
                self.assertFalse(frame().controls_valid)
                before = app.state.last_packet
                receive(100, pressed=True)
                app._drain()
                result = frame()
                print(f"P1-01 seq 100(A) → 101(release) → 102..117 → drain → 100(A): "
                      f"valid={result.controls_valid} buttons={result.controls.buttons} "
                      f"old={app.state.counts['old']}", flush=True)
                self.assertEqual((result.controls_valid, result.controls.buttons,
                                  app.state.counts["old"], app.state.last_packet),
                                 (False, 0, 1, before))

    def test_p1_02_cielo_watchdog_after_130ms_write_delay(self):
        captured = []
        paused = False

        class Probe(MemorySink):
            def write(self, wire):
                nonlocal paused
                captured.append((time.monotonic_ns(), wire))
                # Canonical disconnected frames always have age UINT16_MAX.
                if not paused and receiver.service.state.frame(
                        receiver.service.clock() // 1_000_000).controls_valid:
                    paused = True
                    time.sleep(0.130)
                return super().write(wire)

        with peer_socket() as peer:
            config = loop_config(peer.getsockname()[1])
            receiver = RunningReceiver(config, Probe())
            with receiver:
                peer.sendto(packet(seq=100, raw=xinput(high=0x10)),
                            (config.bind_ip, config.bind_port))
                until(lambda: any(b - a >= 100_000_000
                                  for (a, _), (b, _) in zip(captured, captured[1:])))
            self.assertIsNone(receiver.error)

        for (a, first), (b, second) in zip(captured, captured[1:]):
            if b - a >= 100_000_000:
                break
        gap_ms = (b - a) / 1e6
        decoded = [list(map(int, row.split())) for row in oracle(
            [f"D 0 {first.hex()}", "T 100", f"D {int(gap_ms)} {second.hex()}"], mega=True)]
        states = [(row[3], row[6]) for row in decoded]
        print(f"P1-02 UART gap={gap_ms:.3f}ms, Cielo (controlsUsable, buttons) "
              f"first/watchdog/resumed={states}", flush=True)
        self.assertGreaterEqual(gap_ms, 130)
        self.assertEqual(states, [(1, 128), (0, 0), (0, 0)])


class VirtualClock:
    def __init__(self):
        self.now = 3_000_000_000
        self.offset = 8_000_000_000

    def monotonic(self):
        return self.now

    def wall(self):
        return self.now + self.offset

    def advance(self, ms):
        self.now += ms * 1_000_000


class SyntheticSocket:
    def __init__(self):
        self.messages = []
        self.acks = []

    def recvmsg(self, *_):
        if not self.messages:
            raise BlockingIOError
        return self.messages.pop(0)

    def sendto(self, data, destination):
        self.acks.append((data, destination))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.clock = VirtualClock()
        self.udp = SyntheticSocket()
        self.sink = MemorySink()
        self.link = True
        config = Config.load(ROOT / "config.loopback.toml")
        self.tx = Transmitter(self.sink, "SIMULATION", clock=self.clock.monotonic)
        self.app = Service(config, self.udp, self.tx, link=lambda: self.link,
                           clock=self.clock.monotonic, wall_clock=self.clock.wall)

    def queue(self, seq, *, age=0, overflow=None, flags=0, missing=False, **fields):
        sec, ns = divmod(self.clock.wall() - age * 1_000_000, 1_000_000_000)
        ancillary = [] if missing else [(socket.SOL_SOCKET, SO_TIMESTAMPNS, TIMESPEC.pack(sec, ns))]
        if overflow is not None:
            ancillary.append((socket.SOL_SOCKET, SO_RXQ_OVFL, OVERFLOW.pack(overflow)))
        self.udp.messages.append((packet(seq=seq, **fields), ancillary, flags, self.app.expected))

    def receive(self, seq, **fields):
        self.clock.advance(1)
        self.queue(seq, **fields)
        self.app._drain()

    def frame(self):
        return self.app.state.frame(self.clock.now // 1_000_000)

    def check_neutral(self, frame, *, user=False):
        self.assertFalse(frame.controls_valid)
        self.assertEqual(frame.controls, NEUTRAL)
        self.assertEqual(frame.user_valid, user)
        if not user:
            self.assertEqual(frame.user, bytes(32))

    def test_rx_recovery_status_wrap_endpoint_and_user(self):
        self.receive(0xFFFFFFFD, raw=xinput(high=0x10), ep=3, user_valid=True,
                     user_age_ms=0, user_raw="AA" * 32)
        self.app._backlog()
        self.queue(0xFFFFFFFE, raw=xinput(), ep=3, user_valid=True,
                   user_age_ms=0, user_raw="FF" * 32)
        self.app._drain()
        self.check_neutral(self.frame())
        self.assertEqual(self.app.state.packet.seq, 0xFFFFFFFD)
        self.assertEqual(self.app.state.endpoint, 3)
        # A datagram queued at the drain boundary cannot be a recovery input.
        self.queue(0xFFFFFFFE, raw=xinput(), ep=3)
        self.app._drain()
        self.assertEqual(self.app.state.counts["rx"], 1)
        last = self.app.state.last_packet
        for seq in (0xFFFFFFFD, 0xFFFFFFFC):
            self.receive(seq)
            self.assertEqual(self.app.state.last_packet, last)
            self.assertEqual(self.udp.acks, [])
        self.assertEqual(self.app.state.counts["old"], 2)
        self.receive(0xFFFFFFFE, user_valid=True, user_age_ms=0, user_raw="BB" * 32)
        self.assertTrue(self.app.state.active)
        self.assertEqual(self.frame().user, bytes([0xBB]) * 32)
        self.check_neutral(self.frame(), user=True)
        self.assertEqual(len(self.udp.acks), 1)
        self.receive(0xFFFFFFFF, raw=b"invalid", ep=3)
        self.check_neutral(self.frame())
        self.receive(0, raw=xinput(), ep=4)
        self.check_neutral(self.frame())
        self.assertEqual(self.app.state.packet.seq, 0)
        self.assertEqual(self.app.state.endpoint, 3)
        self.receive(1, raw=xinput(high=0x10), ep=3)
        self.assertTrue(self.frame().controls_valid)
        self.assertFalse(self.app.state.recovering)
        self.receive(2, addr=2, raw=xinput(), ep=4)
        self.assertTrue(self.frame().controls_valid)
        self.assertEqual(self.app.state.endpoint, 4)

    def test_rx_age_and_ancillary_faults(self):
        for changes, wall_step, invalid in (
                ({"age": 31}, 0, False), ({"age": 32}, 0, True), ({"age": 33}, 0, True),
                ({"overflow": 4}, 0, True), ({"missing": True}, 0, True),
                ({"flags": socket.MSG_CTRUNC}, 0, True), ({}, 2_000_000, True)):
            with self.subTest(changes=changes, wall_step=wall_step):
                self.setUp()
                self.receive(100, raw=xinput(high=0x10))
                self.clock.advance(40)
                self.clock.offset += wall_step
                self.queue(101, raw=xinput(), **changes)
                self.app._drain()
                self.assertEqual(self.app.state.counts["queue_events"], int(invalid))
                self.assertEqual(self.app.state.counts["kernel_drop"], changes.get("overflow", 0))
                self.assertEqual(self.app.state.packet.seq, 100 if invalid else 101)
                self.assertIs(self.frame().controls_valid, not invalid)

    def test_session_timeout_restarts_and_continuous_status_preserves_watermark(self):
        for elapsed in (1999, 2000, 2001):
            with self.subTest(elapsed=elapsed):
                self.setUp()
                self.receive(100, raw=xinput(), ep=3)
                self.app._backlog()
                self.app._drain()
                self.clock.advance(elapsed)
                self.queue(0)
                self.app._drain()
                self.assertEqual(len(self.udp.acks), int(elapsed >= 2000))
                self.assertEqual(self.app.state.endpoint, 3 if elapsed == 1999 else 0)
                self.check_neutral(self.frame())
        self.link = False
        self.app._update_link(self.clock.now)
        self.link = True
        self.app._update_link(self.clock.now)
        self.receive(0, raw=xinput(high=0x10), ep=4)
        for seq in range(1, 6):
            self.clock.advance(499)
            self.receive(seq)
            self.assertTrue(self.frame().controls_valid)
        self.receive(0, raw=xinput(high=0))
        self.assertEqual(self.frame().controls.buttons, 128)

    def test_uart_gap_boundaries_and_repeat(self):
        for gap in (99, 100, 101):
            with self.subTest(gap=gap):
                self.setUp()
                self.receive(100, raw=xinput(high=0x10))
                self.app._send()
                self.clock.advance(gap)
                self.app._send()
                self.assertEqual(self.app.state.counts["uart_gap"], int(gap >= 100))
                self.assertEqual(self.sink.wire, encode(self.frame()))
                self.assertEqual(self.frame().controls_valid, gap < 100)

        # A second gap while still waiting, followed by recovery and another gap.
        self.clock.advance(100)
        self.app._send()
        self.assertEqual(self.app.state.counts["uart_gap"], 2)
        self.app._drain()
        for seq in (100, 99, 101):
            self.receive(seq)
            self.check_neutral(self.frame())
        self.receive(102, raw=b"invalid")
        self.check_neutral(self.frame())
        self.receive(103, raw=xinput())
        self.assertTrue(self.frame().controls_valid)
        self.app._send()
        self.clock.advance(100)
        self.app._send()
        self.assertEqual(self.app.state.counts["uart_gap"], 3)
        self.check_neutral(self.frame())

    def test_uart_gap_during_select_drain_pending_and_encode(self):
        for location in ("select", "drain", "pending", "encode"):
            with self.subTest(location=location):
                self.setUp()
                self.receive(100, raw=xinput(high=0x10))
                self.app._send()
                self.clock.advance(99)
                self.queue(101, raw=xinput(high=0x10))
                stop = threading.Event()
                original_recv = self.udp.recvmsg
                calls = 0

                def select_once(*_):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        stop.set()
                    if calls == 1 and location == "select":
                        self.clock.advance(1)
                    return ([self.udp], [], [])

                def delayed_recv(*args):
                    if self.udp.messages:
                        self.clock.advance(1)
                    return original_recv(*args)

                def delayed_pending():
                    self.clock.advance(1)
                    return 0

                def delayed_encode(frame):
                    self.clock.advance(1)
                    return encode(frame)

                if location == "drain":
                    self.udp.recvmsg = delayed_recv
                if location == "pending":
                    self.sink.pending = delayed_pending
                with patch("gamepad_receiver.service.select.select", select_once):
                    if location == "encode":
                        with patch("gamepad_receiver.uart_transport.encode", delayed_encode):
                            self.app.run(stop)
                    else:
                        self.app.run(stop)
                self.assertEqual(self.app.state.counts["uart_gap"], 1)
                self.check_neutral(self.frame())
                self.assertEqual(self.sink.wire, encode(self.frame()))
                self.app._drain()
                self.receive(102)
                self.check_neutral(self.frame())
                self.receive(103, raw=xinput())
                self.assertTrue(self.frame().controls_valid)

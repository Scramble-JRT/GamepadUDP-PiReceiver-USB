"""No hardware. A fresh PTY, local UDP peer and console pipe per session."""
import contextlib
import os
import select
import socket
import threading
import time
import tty
import unittest
from unittest.mock import patch
import serial

from gamepad_receiver.__main__ import main
from gamepad_receiver.service import udp_socket
from gamepad_receiver.uart_transport import Transmitter, UsbSink
from gamepad_receiver.usb_session import UsbSession, READY, Halt
from support import packet, xinput, loop_config, peer_socket


def wait(predicate):
    end = time.monotonic() + 2
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("timeout")
        time.sleep(.001)


class Bench:
    def __init__(self, resources, pad=False, arduino=False, verify_neutral=False):
        self.peer = resources.enter_context(peer_socket())
        config = loop_config(self.peer.getsockname()[1], ack=False)
        self.addr = (config.bind_ip, config.bind_port)
        udp = None if arduino else resources.enter_context(udp_socket(config))
        self.master, slave = os.openpty()
        tty.setraw(slave)
        ctl, self.console = os.pipe()
        for fd in (slave, ctl, self.console):
            resources.callback(os.close, fd)
        resources.callback(self.disconnect)
        self.sink = UsbSink.__new__(UsbSink)
        path = os.ttyname(slave)
        assert path.startswith('/dev/pts/')
        self.sink.serial = serial.Serial(path, 250000, timeout=0, write_timeout=0)
        resources.callback(self.sink.close)
        self.tx = Transmitter(self.sink, 'TEST')
        if pad or arduino:
            from gamepad_receiver.headless import PadSession, PtySink
            self.sink.close()
            self.sink = self.tx.sink = PtySink(slave)
            resources.callback(self.sink.close)
            from gamepad_receiver.arduino_session import ArduinoSession
            if arduino:
                self.app = ArduinoSession(config, udp, self.tx, link=lambda: True,
                                          verify_neutral=verify_neutral)
                resources.callback(lambda: self.app.udp.close() if self.app.udp is not None else None)
            else:
                self.app = PadSession(config, udp, self.tx, link=lambda: True)
        else:
            self.app = UsbSession(config, udp, self.tx, link=lambda: True, control=ctl)
        self.stop = threading.Event()
        self.errors = []
        self.thread = threading.Thread(target=self.run)
        self.seq = 0

    def run(self):
        try:
            self.app.run(self.stop)
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.sink.close()

    def disconnect(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None

    def push(self, raw=xinput()):
        self.seq += 1
        self.peer.sendto(packet(seq=self.seq, reports=self.seq, raw=raw), self.addr)

    def quiet(self):
        assert not select.select([self.master, self.peer], [], [], .01)[0]

    def ready(self):
        os.write(self.master, READY[:4])
        self.quiet()
        os.write(self.master, READY[4:])
        wait(lambda: self.app.ticket is not None and self.app.phase == 'WAIT START')

    def start(self):
        os.write(self.console, self.app.ticket)
        wait(lambda: self.app.phase == 'WAIT INPUT')

    def arm(self):
        self.ready()
        self.start()

    def receive(self):
        assert select.select([self.master], [], [], 1)[0], self.errors
        data = os.read(self.master, 1000)
        assert len(data) == 50 and data[-1] == 0
        return data

    def stopped(self):
        self.thread.join(2)
        assert not self.thread.is_alive()
        assert self.app.phase == 'STOPPED' and not self.sink.serial.is_open
        assert self.app.state.last_decode is None
        assert not self.app.snapshot['uart']['tx_enabled']
        n = self.tx.success
        self.push()
        if self.master is not None:
            self.quiet()
        assert self.tx.success == n
        with unittest.TestCase().assertRaises(Halt):
            self.app.run(self.stop)




@contextlib.contextmanager
def session():
    with contextlib.ExitStack() as resources:
        b = Bench(resources)
        b.push(xinput(high=16))
        b.thread.start()
        try:
            yield b
        finally:
            b.stop.set()
            b.thread.join(2)
            assert not b.thread.is_alive()


class SessionTests(unittest.TestCase):
    def test_busy_wait_cutoff_and_normal_stop(self):
        with session() as b:
            for _ in range(5):
                b.push()
                time.sleep(.003)
            b.quiet()
            b.ready()
            for _ in range(5):
                b.push(xinput(high=32))
                time.sleep(.003)
            b.quiet()
            self.assertTrue(b.app.snapshot['uart']['controls_valid'])
            self.assertFalse(b.app.snapshot['uart']['tx_enabled'])
            b.start()
            b.quiet()
            self.assertEqual(b.tx.success, 0)
            for _ in range(6):
                b.push(xinput(high=16))
                b.receive()
            b.stop.set()
            b.stopped()
            self.assertEqual(b.errors, [])
            self.assertEqual(b.tx.success, 6)

    def test_no_ready_wrong_ready_early_start(self):
        for mode in ['timeout', 'wrong', 'early']:
            with self.subTest(mode=mode), session() as b:
                if mode == 'timeout':
                    b.app.deadline = 0
                elif mode == 'wrong':
                    os.write(b.master, b'unsupported\n')
                else:
                    os.write(b.console, b'START\n')
                b.stopped()
                self.assertEqual(b.tx.success, 0)
                self.assertIsInstance(b.errors[0], Halt)

    def test_expiry_no_auto_resume(self):
        with session() as b:
            b.arm()
            b.push()
            b.receive()
            b.stopped()
            self.assertRegex(str(b.errors[0]), 'expired|UART gap')

    def test_disconnect_reconnect_and_restart(self):
        with session() as b:
            b.arm()
            b.push()
            b.receive()
            b.disconnect()
            b.stopped()
            self.assertTrue(b.errors)
        with session() as b:
            b.push()
            b.quiet()
            b.ready()
            old = b.app.ticket
            b.push()
            b.quiet()
            b.start()
            b.quiet()
            b.push()
            b.receive()
            b.stop.set()
            b.stopped()
        with session() as b:
            b.ready()
            os.write(b.console, old)
            b.stopped()
            self.assertEqual(b.tx.success, 0)

    def test_partial_and_exception_latch(self):
        for partial in [True, False]:
            with self.subTest(partial=partial), session() as b:
                b.arm()
                calls = []
                def fault(data):
                    calls.append(data)
                    if partial:
                        return os.write(b.sink.serial.fileno(), data[:17])
                    raise OSError("injected failure")
                b.sink.write = fault
                b.push()
                b.thread.join(2)
                if select.select([b.master], [], [], 0)[0]:
                    self.assertEqual(os.read(b.master, 200), calls[0][:17])
                b.stopped()
                self.assertEqual(len(calls), 1)
                self.assertEqual(b.tx.success, 0)
                self.assertEqual(b.tx.partial, int(partial))
                self.assertIn('USB TX failed', str(b.errors[0]))

    def test_receiver_restart_and_wrong_peer(self):
        for fault in ['restart','source','decode']:
            with self.subTest(fault=fault), session() as b:
                b.arm()
                b.push()
                b.receive()
                if fault == 'restart':
                    os.write(b.master, READY)
                elif fault == 'source':
                    with peer_socket() as other:
                        other.sendto(packet(seq=3,raw=xinput()), b.addr)
                else:
                    b.push(b'?')
                b.stopped()
                self.assertTrue(b.errors)
                self.assertEqual(b.tx.success, 1)

    def test_delay_no_catch_up(self):
        with session() as b:
            b.arm()
            writes = []
            real = b.sink.write
            def delayed(data):
                if not writes:
                    time.sleep(.013)
                result = real(data)
                writes.append(time.monotonic_ns())
                return result
            b.sink.write = delayed
            for _ in range(3):
                b.push()
                b.receive()
            b.stop.set()
            b.stopped()
            self.assertFalse(b.errors)
            self.assertGreaterEqual(b.tx.skip, 1)
            self.assertTrue(all(y-x >= 8_000_000 for x,y in zip(writes,writes[1:])))

    def test_queue_spans_start_no_empty_required(self):
        from collections import deque
        from gamepad_receiver.service import SO_TIMESTAMPNS, TIMESPEC
        with contextlib.ExitStack() as resources:
            b = Bench(resources)
            b.app.stop = b.stop
            cutoff = b.app.wall_clock()
            b.app.wall_clock = lambda:cutoff
            q = deque()
            for seq in range(1, 261):
                anc = [(socket.SOL_SOCKET, SO_TIMESTAMPNS,
                        TIMESPEC.pack(*divmod(cutoff+seq-259, 10**9)))]
                q.append((packet(seq=seq, raw=xinput(high=16)), anc, 0, b.app.expected))
            def recv(*args):
                self.assertTrue(q)
                return q[0] if len(args)==3 else q.popleft()
            from types import SimpleNamespace
            b.app.udp = SimpleNamespace(recvmsg=recv)
            b.app._fence()
            self.assertEqual(len(q), 1)
            self.assertEqual(b.app.state.watermark, 259)
            self.assertIsNone(b.app.state.last_decode)
            self.assertEqual(b.tx.success, 0)
            b.quiet()

    def test_bad_time_and_replay(self):
        from gamepad_receiver.service import SO_TIMESTAMPNS, TIMESPEC
        with contextlib.ExitStack() as resources:
            b = Bench(resources)
            b.app.stop = b.stop
            b.app._fence()
            for age in [None, 33_000_000]:
                anc = [] if age is None else [(socket.SOL_SOCKET, SO_TIMESTAMPNS,
                    TIMESPEC.pack(*divmod(time.time_ns()-age, 10**9)))]
                with self.assertRaises(Halt):
                    b.app._rx_timestamp(anc, 0)
            b.quiet()
        with session() as b:
            b.ready()
            b.start()
            b.seq = 0
            b.push()
            b.stopped()
            self.assertEqual(b.tx.success, 0)
            self.assertIn('sequence',str(b.errors[0]))

    def test_explicit_stop_during_output_preparation(self):
        with session() as b:
            b.arm()
            original = b.sink.write
            def cancel(data):
                b.stop.set()
                return original(data)
            b.sink.write = cancel
            b.push()
            b.stopped()
            self.assertEqual(b.tx.success, 0)

    def test_default_no_open_and_unsupported(self):
        for args in ([], ['--real-usb','--config','config.example.toml']):
            with patch('sys.argv',['app']+args), patch('signal.signal'), \
                 patch('gamepad_receiver.__main__.UsbSink') as usb, \
                 patch('gamepad_receiver.__main__.SerialSink') as gpio, \
                 patch('gamepad_receiver.__main__.Service.run') as run:
                self.assertEqual(main(), int(bool(args)))
                self.assertEqual(run.called, not args)
                usb.assert_not_called()
                gpio.assert_not_called()

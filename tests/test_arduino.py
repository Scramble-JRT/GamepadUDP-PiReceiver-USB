"""ArduinoReady simulation: local datagrams and PTYs only."""
import contextlib
import dataclasses
import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from gamepad_receiver.arduino_session import ARDUINO_READY, NeutralInputs, LIMIT_NS
from gamepad_receiver.packet import parse
from gamepad_receiver.service import SO_TIMESTAMPNS, TIMESPEC
from gamepad_receiver.usb_session import Halt, READY
from support import ROOT, loop_config, packet, peer_socket, xinput
from test_headless import unpack
from test_service import http_state
from test_session import Bench, wait


def notify(b):
    os.write(b.master, ARDUINO_READY)
    wait(lambda: b.app.snapshot["communication"]["reason"] == "新着中立待ち")


@contextlib.contextmanager
def session(ready=True, verify_neutral=False):
    with contextlib.ExitStack() as resources:
        b = Bench(resources, arduino=True, verify_neutral=verify_neutral)
        b.thread.start()
        try:
            if ready:
                notify(b)
            yield b
        finally:
            b.stop.set()
            b.thread.join(2)
            assert not b.thread.is_alive()


class ArduinoTests(unittest.TestCase):
    def test_no_notice_or_truncated(self):
        for prefix in (b"", ARDUINO_READY[:-1]):
            with session(False) as b:
                if prefix:
                    os.write(b.master, prefix)
                for _ in range(5):
                    b.push()
                b.quiet()
                b.app.deadline = b.app.clock()
                b.stopped()
                self.assertIn("timeout", b.app.recovery_reason)
                self.assertEqual(b.tx.success, 0)

    def test_wrong_version_old_line_and_duplicate(self):
        for data in (b"ArduinoReady 2\r\n", READY, b"BOOT " + b"Kit" + b"Rx2 1\r\n",
                     b"ArduinoReady 1\n", ARDUINO_READY*2):
            with session(False) as b:
                os.write(b.master, data)
                b.stopped()
                self.assertTrue(b.errors)
                self.assertEqual(b.tx.success, 0)
        with session() as b:
            b.push()
            b.receive()
            os.write(b.master, ARDUINO_READY)
            b.stopped()
            self.assertEqual(b.tx.success, 1)
            self.assertTrue(b.errors)

    def test_fragmented_ready_and_neutral_then_buttons(self):
        with session(False) as b:
            os.write(b.master, ARDUINO_READY[:8])
            for _ in range(4):
                b.push()
            b.quiet()
            os.write(b.master, ARDUINO_READY[8:])
            wait(lambda: b.app.phase == 'WAIT INPUT')
            b.quiet()
            for raw in (xinput(low=16), xinput(low=32), xinput(lt=1),
                        xinput(axes=(0,0,1,0))):
                b.push(raw)
                b.quiet()
            self.assertEqual(b.tx.success, 0)
            for low, expected in [(0,0),(16,32),(32,16),(48,48)]:
                b.push(xinput(low=low))
                self.assertEqual(unpack(b.receive())[3], expected)
            self.assertGreaterEqual(b.tx.gap_min_ns, 8_000_000)
            b.stop.set()
            b.stopped()
            self.assertEqual(b.tx.success, 4)
            self.assertFalse(b.errors)

    def test_no_pre_ready_socket_or_replay(self):
        with session(False) as b:
            for _ in range(6):
                b.push()
            b.quiet()
            self.assertIsNone(b.app.udp)
            notify(b)
            self.assertIsNone(b.app.state.last_decode)
            b.quiet()
            b.push()
            b.receive()

    def test_guard_deadline_before_syscall(self):
        with contextlib.ExitStack() as stack:
            b = Bench(stack, arduino=True)
            app = b.app
            app.stop = b.stop
            app._ready()
            t = app.clock() // 1_000_000 * 1_000_000 + 999_999
            app.state.accept_ns(parse(packet(raw=xinput())), t)
            app.phase = 'ACTIVE'
            app.clock = lambda: t + LIMIT_NS - 1
            app._guard()
            app.clock = lambda: t + LIMIT_NS
            with self.assertRaisesRegex(Halt, "expired"):
                b.sink.write(bytes(50))
            b.quiet()

    def test_precise_deadline_and_status(self):
        t = 1_999_999
        for delta in [LIMIT_NS - 1, LIMIT_NS]:
            s = NeutralInputs(None)
            s.set_link(True, 0)
            s.accept_ns(parse(packet(seq=1,raw=xinput())), t)
            s.accept_ns(parse(packet(seq=2)), t+90_000_000)
            self.assertEqual(s.last_input_ns, t)
            if delta == LIMIT_NS:
                with self.assertRaisesRegex(Halt, "expired"):
                    s.check_age(t + delta)
                with self.assertRaisesRegex(Halt, "expired"):
                    s.accept_ns(parse(packet(seq=3,raw=xinput())), t + delta)
            else:
                s.check_age(t + delta)
                s.accept_ns(parse(packet(seq=3,raw=xinput())), t + delta)

    def test_unknown_stale_and_wrong_peer(self):
        with contextlib.ExitStack() as stack:
            b = Bench(stack, arduino=True)
            b.app.stop = b.stop
            b.app._ready()
            for age in [None, 33_000_000]:
                anc = [] if age is None else [(socket.SOL_SOCKET, SO_TIMESTAMPNS,
                    TIMESPEC.pack(*divmod(time.time_ns()-age, 10**9)))]
                with self.assertRaises(Halt):
                    b.app._rx_timestamp(anc, 0)
            b.quiet()
        with session() as b, peer_socket() as wrong:
            wrong.sendto(packet(raw=xinput()), b.addr)
            b.stopped()
            self.assertEqual(b.tx.success, 0)
            self.assertIn("src", b.app.recovery_reason)

    def test_disconnect_expiration_and_reconnect(self):
        for unplug in (False, True):
            with session() as b:
                b.push()
                b.receive()
                if unplug:
                    b.disconnect()
                b.stopped()
                self.assertEqual(b.tx.success, 1)
                self.assertTrue(b.errors)
                self.assertEqual(b.app.snapshot["communication"]["state"], "送信停止")
                if not unplug:
                    self.assertEqual(b.app.recovery_reason, "input expired")
            with session(False) as b:
                b.push()
                b.quiet()
                notify(b)
                b.quiet()
                b.push()
                b.receive()

    def test_partial_and_exception(self):
        for partial in (True, False):
            with session() as b:
                real = os.write
                def fault(fd, data):
                    if fd != b.app.fd:
                        return real(fd, data)
                    if partial:
                        return real(fd, data[:17])
                    raise OSError("mock IO")
                with patch("os.write", side_effect=fault) as writer:
                    b.push()
                    if partial:
                        self.assertTrue(select.select([b.master],[],[],1)[0])
                        self.assertEqual(len(os.read(b.master, 100)),17)
                    b.stopped()
                    self.assertEqual(sum(c.args[0]==b.app.fd for c in writer.call_args_list),1)
                self.assertEqual(b.tx.errors, 1)
                self.assertEqual(b.tx.success, 0)

    def test_exit_before_write(self):
        with session() as b:
            real = b.sink.write
            def cancel(data):
                b.stop.set()
                return real(data)
            b.sink.write = cancel
            b.push()
            b.stopped()
            self.assertEqual(b.tx.success, 0)

    def test_no_stdin_http_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp, peer_socket() as peer:
            cfg = loop_config(peer.getsockname()[1], ack=False)
            path = Path(tmp) / 'loop.toml'
            path.write_text('\n'.join(f'{k} = {json.dumps(v)}'
                                      for k,v in dataclasses.asdict(cfg).items()))
            master, slave = os.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            args = ['sh','-c','exec "$@" 0<&-', 'closed', sys.executable, '-B',
                    '-m','gamepad_receiver','--config',str(path),'--arduino-pty-fd',str(slave)]
            with subprocess.Popen(args, cwd=ROOT, pass_fds=(slave,),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
                try:
                    self.assertTrue(select.select([p.stdout], [], [], 3)[0])
                    self.assertIn(b'BENCH PTY', p.stdout.readline())
                    def send(seq):
                        peer.sendto(packet(seq=seq,reports=seq,raw=xinput()),
                                    (cfg.bind_ip,cfg.bind_port))
                    def state():
                        s = http_state(cfg.monitor_port)
                        for key in ("network","recovery","counters","uart","axes","buttons",
                                    "pad","udp","lan","sample_monotonic_ms"):
                            self.assertIn(key, s)
                        for key in ("mode","output","controls_valid","tx_enabled","skip","ok"):
                            self.assertIn(key, s["uart"])
                        self.assertEqual(s['uart']['tx_enabled'],s['communication']['state']=='通信中')
                        return s['communication']
                    send(1)
                    self.assertEqual(state()['reason'], '通知待ち')
                    os.write(master, ARDUINO_READY)
                    wait(lambda: state()['reason']=='新着中立待ち')
                    self.assertFalse(select.select([master],[],[],.01)[0])
                    send(2)
                    self.assertTrue(select.select([master],[],[],1)[0])
                    unpack(os.read(master,100))
                    wait(lambda: state()['state']=='通信中')
                    wait(lambda: state()['state']=='送信停止')
                    self.assertEqual(state()['reason'],'input expired')
                    send(3)
                    self.assertFalse(select.select([master],[],[],.02)[0])
                    p.terminate()
                    self.assertEqual(p.wait(3),1)
                    self.assertNotIn(b'Traceback',p.stderr.read())
                finally:
                    if p.poll() is None:
                        p.terminate()

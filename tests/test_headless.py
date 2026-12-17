"""Loopback UDP + PTY only. No console commands."""
import contextlib
import dataclasses
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from gamepad_receiver.uart_frame import BODY, crc16
from gamepad_receiver.usb_session import READY
from support import ROOT, loop_config, packet, peer_socket, xinput
from test_session import Bench, wait


@contextlib.contextmanager
def pad(ready=True):
    with contextlib.ExitStack() as stack:
        b = Bench(stack, pad=True)
        b.thread.start()
        try:
            if ready:
                handshake(b)
            yield b
        finally:
            b.stop.set()
            b.thread.join(2)
            assert not b.thread.is_alive()


def handshake(b):
    os.write(b.master, READY)
    wait(lambda: b.app.phase == "WAIT INPUT")


def begin(b):
    b.push()
    b.push(xinput(low=16))
    return unpack(b.receive())


def unpack(wire):
    raw = bytearray()
    i = 0
    while i < 49:
        n = wire[i]
        assert n and i + n <= 49
        raw.extend(wire[i+1:i+n])
        i += n
        if i < 49:
            raw.append(0)
    assert wire[49:] == b'\0' and crc16(raw[:-2]) == int.from_bytes(raw[-2:], "little")
    return BODY.unpack(raw[:-2])


class PadTests(unittest.TestCase):
    def test_no_ready_and_held_across_ready(self):
        with pad(False) as b:
            b.push()
            b.push(xinput(low=16))
            b.quiet()
            handshake(b)
            for _ in range(3):
                b.push(xinput(low=16))
            b.quiet()
            self.assertEqual(b.tx.success, 0)
            self.assertFalse(b.app.snapshot["uart"]["tx_enabled"])
            self.assertEqual(begin(b)[3], 0)

    def test_non_neutral_consumes_edge(self):
        with pad() as b:
            for extra in [dict(lt=1), dict(high=16), dict(axes=(1,0,0,0)),
                          dict(axes=(0,0,0,-30000))]:
                b.push()
                b.push(xinput(low=16, **extra))
                b.push(xinput(low=16))
                b.quiet()
            self.assertEqual(b.tx.success, 0)
            begin(b)

    def test_mask_and_no_prepress_replay(self):
        with pad() as b:
            b.push(xinput(high=16, lt=32))
            b.quiet()
            b.push(xinput(low=16))
            fields = unpack(b.receive())
            self.assertEqual(fields[1:2], (3,))
            self.assertEqual(fields[3:10], (0,128,128,128,128,0,0))
            b.push(xinput(low=16, high=16))
            self.assertEqual(unpack(b.receive())[3], 1 << 7)
            b.push(xinput(low=32))
            b.stopped()
            self.assertEqual(b.app.recovery_reason, "BACK")
            self.assertEqual(b.tx.success, 2)
            self.assertGreaterEqual(b.tx.gap_min_ns, 8_000_000)

    def test_back_same_report(self):
        with pad() as b:
            b.push()
            b.push(xinput(low=48))
            b.stopped()
            self.assertEqual(b.app.recovery_reason, "BACK")
            self.assertEqual(b.tx.success, 0)

    def test_back_same_batch(self):
        for keys in [(16,32,0), (32,16)]:
            with pad() as b:
                allow = threading.Event()
                drain = b.app._drain
                def gated():
                    assert allow.wait(1)
                    drain()
                b.app._drain = gated
                b.push()
                for key in keys:
                    b.push(xinput(low=key))
                allow.set()
                b.stopped()
                self.assertEqual(b.app.recovery_reason, "BACK")
                self.assertEqual(b.tx.success, 0)

    def test_changed_in_start_batch(self):
        with pad() as b:
            allow = threading.Event()
            drain = b.app._drain
            def gated():
                assert allow.wait(1)
                drain()
            b.app._drain = gated
            b.push()
            b.push(xinput(low=16))
            b.push(xinput(lt=1))
            allow.set()
            b.stopped()
            self.assertEqual(b.app.recovery_reason, "non-neutral first frame")
            self.assertEqual(b.tx.success, 0)

    def test_back_requires_new_release(self):
        with pad() as b:
            begin(b)
            b.push(xinput(low=32))
            b.stopped()
            self.assertFalse(b.errors)
        with pad() as b:
            b.push(xinput(low=16))
            b.quiet()
            b.push()
            b.quiet()
            b.push(xinput(low=16))
            unpack(b.receive())

    def test_loss_and_fresh_session(self):
        for disconnect in (True, False):
            with pad() as b:
                begin(b)
                if disconnect:
                    b.disconnect()
                b.stopped()
                self.assertTrue(b.errors)
                self.assertEqual(b.tx.success, 1)
            with pad(False) as b:
                b.push()
                b.push(xinput(low=16))
                b.quiet()
                handshake(b)
                b.push(xinput(low=16))
                b.quiet()
                begin(b)

    def test_second_ready_stops(self):
        with pad() as b:
            begin(b)
            os.write(b.master, READY)
            b.stopped()
            self.assertTrue(b.errors)
            self.assertEqual(b.tx.success, 1)

    def test_closed_stdin(self):
        with tempfile.TemporaryDirectory() as tmp, peer_socket() as peer:
            cfg = loop_config(peer.getsockname()[1], ack=False)
            dest = (cfg.bind_ip, cfg.bind_port)
            path = Path(tmp) / 'test.toml'
            path.write_text('\n'.join(f'{k} = {json.dumps(v)}'
                                      for k,v in dataclasses.asdict(cfg).items()))
            master, slave = os.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            args = ['sh','-c','exec "$@" 0<&-', 'closed', sys.executable, '-B',
                    '-m','gamepad_receiver','--config',str(path),'--bench-pty-fd',str(slave)]
            with subprocess.Popen(args, cwd=ROOT, pass_fds=(slave,),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
                try:
                    self.assertTrue(select.select([p.stdout], [], [], 3)[0])
                    self.assertIn(b'BENCH PTY', p.stdout.readline())
                    def send(seq, low):
                        peer.sendto(packet(seq=seq, reports=seq, raw=xinput(low=low)), dest)
                    send(1,0)
                    send(2,16)
                    self.assertFalse(select.select([master], [], [], .03)[0])
                    os.write(master, READY)
                    from test_service import http_state
                    wait(lambda: http_state(cfg.monitor_port)['uart']['output']=='WAIT INPUT')
                    send(3,0)
                    send(4,16)
                    self.assertTrue(select.select([master], [], [], 1)[0])
                    self.assertEqual(unpack(os.read(master,100))[3], 0)
                    send(5,32)
                    code = p.wait(3)
                    err = p.stderr.read()
                    self.assertEqual(code, 0, err)
                    self.assertIn(b"Pi writes=1", err)
                    self.assertFalse(select.select([master], [], [], .02)[0])
                finally:
                    if p.poll() is None:
                        p.terminate()

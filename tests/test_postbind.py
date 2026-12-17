"""Synthetic UDP/PTY regression for the generic verification mode."""
import os
import threading
import time
import unittest
from unittest.mock import patch

from gamepad_receiver import arduino_session as module
from gamepad_receiver.__main__ import main
from gamepad_receiver.service import udp_socket, SO_RXQ_OVFL, OVERFLOW, SO_TIMESTAMPNS
from gamepad_receiver.uart_frame import encode, Frame
from support import packet, xinput
from test_arduino import session, notify, ARDUINO_READY
from test_session import wait


class Inject:
    def __init__(self, config, missing):
        self.sock = udp_socket(config)
        self.missing = missing

    def fileno(self):
        return self.sock.fileno()

    def close(self):
        self.sock.close()

    def recvmsg(self, *args):
        data, anc, flags, peer = self.sock.recvmsg(*args)
        if self.missing:
            anc = [c for c in anc if c[1] != SO_TIMESTAMPNS]
        else:
            import socket
            anc.append((socket.SOL_SOCKET, SO_RXQ_OVFL, OVERFLOW.pack(3)))
        return data, anc, flags, peer


class PostBind(unittest.TestCase):
    def test_continuous_without_bench_cutoff(self):
        with session(False,verify_neutral=True) as b:
            done = threading.Event()
            def stream():
                while not done.is_set():
                    b.push()
                    done.wait(.016)
            t = threading.Thread(target=stream)
            t.start()
            try:
                wait(lambda: b.seq >= 4)
                os.write(b.master, ARDUINO_READY[:-1])
                b.quiet()
                self.assertIsNone(b.app.udp)
                self.assertFalse(b.app.snapshot['network']['udp_bound'])
                self.assertEqual(b.tx.success,0)
                os.write(b.master, ARDUINO_READY[-1:])
                expected = {encode(Frame(age,True,True)) for age in range(100)}
                for _ in range(135):
                    self.assertIn(b.receive(), expected)
                self.assertGreater(b.tx.last_ns-b.app.events["bound_ns"],2_000_000_000)
                self.assertTrue(b.app.snapshot["receiver"]["neutral_only"])
                self.assertTrue(b.app.snapshot["network"]["udp_bound"])
                self.assertLess(b.app.events["ready_ns"],b.app.events["bound_ns"])
                self.assertLess(b.app.events["bound_ns"],b.app.events["first_rx_ns"])
                self.assertGreaterEqual(b.tx.gap_min_ns,8_000_000)
                b.stop.set()
            finally:
                done.set()
                t.join()
            b.stopped()
            self.assertFalse(b.errors)
            self.assertEqual(b.app.udp.fileno(),-1)

    def test_competition(self):
        with session(False,verify_neutral=True) as b, udp_socket(b.app.config) as occupied:
            os.write(b.master,ARDUINO_READY)
            b.stopped()
            self.assertEqual(b.tx.success,0)
            self.assertEqual(occupied.getsockname(),b.addr)
            self.assertIsNone(b.app.udp)
            self.assertIsInstance(b.errors[0],OSError)

    def test_first_missing_time_or_overflow(self):
        for missing in (False,True):
            with patch.object(module,'udp_socket',lambda cfg: Inject(cfg,missing)), session(verify_neutral=True) as b:
                b.push()
                b.stopped()
                self.assertEqual(b.tx.success,0)
                self.assertTrue(b.errors)
                if not missing:
                    self.assertEqual(b.app.snapshot["receiver"]["kernel_drop"],3)

    def test_first_sender_drop(self):
        with session(verify_neutral=True) as b:
            b.peer.sendto(packet(raw=xinput(),dropped=1),b.addr)
            b.stopped()
            self.assertEqual(b.tx.success,0)
            self.assertIn("sender drop", str(b.errors[0]))

    def test_neutral_only(self):
        for raw in (xinput(low=16), xinput(low=32), xinput(axes=(1,0,0,0)), xinput(rt=1)):
            with session(verify_neutral=True) as b:
                b.push()
                b.receive()
                b.push(raw)
                b.stopped()
                self.assertTrue(b.errors)
                self.assertEqual(b.tx.success,1)

    def test_same_address_restart(self):
        with session(verify_neutral=True) as b:
            b.push()
            b.receive()
            cfg = b.app.config
            b.disconnect()
            b.stopped()
            self.assertEqual(b.app.udp.fileno(),-1)
        with session(False,verify_neutral=True) as c:
            # Reuse the previous receiver address with a new simulated peer.
            import dataclasses
            c.app.config = dataclasses.replace(c.app.config,bind_port=cfg.bind_port)
            c.addr = (cfg.bind_ip,cfg.bind_port)
            c.push()
            c.quiet()
            notify(c)
            c.quiet()
            self.assertEqual(c.tx.success,0)
            c.push()
            c.receive()
            c.stopped()
            self.assertEqual(c.app.recovery_reason,'input expired')
            self.assertEqual(c.tx.success,1)

    def test_no_notice_wrong_version_repeat(self):
        for data in (b'', b'ArduinoReady 2\r\n', ARDUINO_READY*2):
            with session(False,verify_neutral=True) as b:
                if data:
                    os.write(b.master,data)
                else:
                    b.app.deadline=b.app.clock()
                b.stopped()
                self.assertEqual(b.tx.success,0)
                self.assertIsNone(b.app.udp)
        with session(verify_neutral=True) as b:
            b.push()
            b.receive()
            os.write(b.master, ARDUINO_READY)
            b.stopped()
            self.assertEqual(b.tx.success,1)
            self.assertTrue(b.errors)

    def test_shutdown_while_full_write_returns(self):
        with session(verify_neutral=True) as b:
            real = b.sink.write
            def finish(data):
                count = real(data)
                b.stop.set()
                return count
            b.sink.write = finish
            b.push()
            b.receive()
            b.stopped()
            self.assertFalse(b.errors)
            self.assertEqual(b.tx.success,1)

    def test_explicit_usb_guards(self):
        for args in (['--real-usb'], ['--verify-neutral'],
                     ['--config','config.usb.example.toml','--verify-neutral',
                      '--real-usb','--ready-protocol','arduino-v1']):
            with patch('sys.argv',['app']+args), patch('signal.signal'), \
                 patch('gamepad_receiver.__main__.UsbSink') as usb, \
                 patch('gamepad_receiver.__main__.udp_socket') as udp:
                self.assertEqual(main(),1)
                usb.assert_not_called()
                udp.assert_not_called()

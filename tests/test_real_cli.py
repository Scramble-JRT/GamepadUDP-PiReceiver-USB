"""Exercise the wired CLI with an injected PTY and loopback-only UDP."""
import contextlib
import errno
import io
import json
import os
import threading
import unittest
import urllib.request
from unittest.mock import patch

import serial

from gamepad_receiver import arduino_session as module
from gamepad_receiver.__main__ import main
from gamepad_receiver.config import Config
from gamepad_receiver.service import udp_socket
from gamepad_receiver.uart_transport import UsbSink
from support import loop_config, peer_socket, packet, xinput
from test_session import wait


class WiredCLI(unittest.TestCase):
    def test_no_ready(self):
        self.check_session("timeout: WAIT READY")

    def test_bind_conflict(self):
        self.check_session(str(OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))))

    def test_disconnect(self):
        self.check_session("disconnect or unexpected receiver data")

    def test_normal(self):
        self.check_session("終了要求")

    def check_session(self, reason):
        normal = reason == "終了要求"
        with contextlib.ExitStack() as stack:
            peer = stack.enter_context(peer_socket())
            local = loop_config(peer.getsockname()[1], ack=False)
            cfg = Config(ack=False, monitor_port=local.monitor_port, uart_transport="usb",
                         uart_device="/dev/serial/by-id/usb-Test-only")
            master, slave = os.openpty()
            stack.callback(os.close, slave)
            close_master = stack.enter_context(contextlib.ExitStack())
            close_master.callback(os.close, master)
            path = os.ttyname(slave)
            self.assertTrue(path.startswith("/dev/pts/"))
            serials, sessions, results = [], [], []

            def fake_open(sink, device):
                self.assertEqual(device, cfg.uart_device)
                sink.serial = serial.Serial(path, 250000, timeout=0, write_timeout=0)
                serials.append(sink.serial)

            run = module.ArduinoSession.run

            def capture(app, stop):
                app.expected = peer.getsockname()
                if reason.startswith("timeout"):
                    app.deadline = app.clock()
                sessions.append((app, stop))
                return run(app, stop)

            if reason.startswith("[Errno"):
                occupied = stack.enter_context(udp_socket(local))
            argv = ["app", "--config", "mock", "--real-usb", "--verify-neutral",
                    "--ready-protocol", "arduino-v1"]
            for mock in (patch("sys.argv", argv), patch("signal.signal"),
                         patch.object(Config, "load", return_value=cfg),
                         patch.object(UsbSink, "__init__", fake_open),
                         patch.object(module.ArduinoSession, "run", capture),
                         patch.object(module, "udp_socket", lambda _: udp_socket(local)),
                         patch("gamepad_receiver.service.carrier_reader", return_value=lambda: True)):
                stack.enter_context(mock)
            log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            thread = threading.Thread(target=lambda: results.append(main()), daemon=True)
            thread.start()
            try:
                wait(lambda: sessions or not thread.is_alive())
                self.assertTrue(sessions, log.getvalue())
                app, stop = sessions[0]
                if not reason.startswith("timeout"):
                    os.write(master, module.ARDUINO_READY)
                if normal or reason.startswith("disconnect"):
                    wait(lambda: app.phase == "WAIT INPUT")
                    if normal:
                        peer.sendto(packet(raw=xinput()), (local.bind_ip, local.bind_port))
                        wait(lambda: app.tx.success == 1)
                        stop.set()
                    else:
                        close_master.close()
                wait(lambda: not serials[0].is_open)
                if not normal:
                    self.assertTrue(thread.is_alive())
                    with urllib.request.urlopen(f"http://127.0.0.1:{cfg.monitor_port}/state.json",
                                                timeout=1) as response:
                        state = json.load(response)
                    self.assertEqual(state["communication"], {"state":"送信停止", "reason":reason})
                    self.assertFalse(state["uart"]["tx_enabled"])
                if reason.startswith("[Errno"):
                    self.assertGreaterEqual(occupied.fileno(), 0)
                else:
                    with udp_socket(local):
                        pass
            finally:
                if sessions:
                    sessions[0][1].set()
                thread.join(2)
            self.assertEqual(results, [0 if normal else 1], log.getvalue())
            self.assertEqual(len(serials), 1)
            self.assertEqual(app.phase, "STOPPED")
            self.assertEqual(app.tx.success, int(normal))
            self.assertEqual(app.snapshot["communication"]["reason"], reason)
            self.assertIn("Receiver stopped: " + reason, log.getvalue())

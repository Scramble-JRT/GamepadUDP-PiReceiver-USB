import concurrent.futures
import contextlib
import dataclasses
import json
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from gamepad_receiver.service import MAX_BATCH, Service, udp_socket
from gamepad_receiver.monitor import Monitor
from gamepad_receiver.uart_frame import Frame, encode
from gamepad_receiver.uart_transport import MemorySink, Transmitter, TxFault
from support import ROOT, loop_config, oracle, packet, peer_socket, xinput


def state_url(port):
    return f"http://127.0.0.1:{port}/state.json"


def http_state(port):
    with urllib.request.urlopen(state_url(port), timeout=1) as response:
        return json.load(response)


class RunningReceiver:
    def __init__(self, config, sink, carrier=lambda: True):
        self.config, self.sink, self.carrier = config, sink, carrier
        self.stop = threading.Event()
        self.error = None

    def __enter__(self):
        with contextlib.ExitStack() as starting:
            udp = starting.enter_context(udp_socket(self.config))
            self.service = Service(self.config, udp, Transmitter(self.sink, "SIMULATION"),
                                   link=self.carrier)
            monitor = starting.enter_context(Monitor(self.config.monitor_port,
                                                     lambda: self.service.snapshot))
            self.loop = threading.Thread(target=self._run, name="test-service")
            http = threading.Thread(target=monitor.serve_forever,
                                    kwargs={"poll_interval": 0.02}, name="test-http")
            http.start()
            starting.callback(http.join, 2)
            starting.callback(monitor.shutdown)
            self.loop.start()
            starting.callback(self.loop.join, 2)
            starting.callback(self.stop.set)
            self.cleanup = starting.pop_all()
        return self

    def __exit__(self, *_):
        self.cleanup.close()
        if self.loop.is_alive():
            raise RuntimeError("receiver failed to stop")

    def _run(self):
        try:
            self.service.run(self.stop)
        except Exception as error:
            self.error = error

    def snapshot(self):
        return self.service.snapshot


def until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError("state transition timed out")


class ServiceTests(unittest.TestCase):
    def test_udp_uart_mega_and_http_with_recovery(self):
        with peer_socket() as peer, peer_socket() as other:
            config = loop_config(peer.getsockname()[1])
            sink = MemorySink()
            carrier = threading.Event()
            carrier.set()
            with RunningReceiver(config, sink, carrier.is_set) as app:
                destination = ("127.0.0.1", config.bind_port)
                other.sendto(packet(seq=77), destination)
                peer.sendto(b"?", destination)
                peer.sendto(packet().ljust(769), destination)
                peer.sendto(packet(seq=7, ms=21).ljust(768), destination)
                reply, source = peer.recvfrom(100)
                self.assertEqual(source, destination)
                self.assertEqual(reply, b"GPACK001\0\0\0\x07\0\0\0\x15")
                peer.sendto(packet(seq=7, reports=999), destination)
                peer.sendto(packet(seq=6, reports=999), destination)
                peer.sendto(packet(seq=8, raw=xinput(high=0x10, axes=(-32768, 0, 0, 0))),
                            destination)
                until(lambda: app.snapshot()["uart"]["controls_valid"])
                state = http_state(config.monitor_port)
                self.assertEqual(state["buttons"], 128)
                self.assertEqual(state["axes"], [0, 128, 128, 128, 0, 0])
                self.assertEqual(state["counters"]["src"], 1)
                self.assertEqual(state["counters"]["bad"], 2)
                self.assertEqual(state["counters"]["old"], 2)
                self.assertEqual(state["counters"]["ack_sent"], 1)
                self.assertEqual(state["uart"]["mode"], "SIMULATION")
                self.assertEqual(oracle([f"D 0 {sink.wire.hex()}"], mega=True)[0].split()[0:5],
                                 ["1", "1", "1", "1", "0"])
                with self.assertRaises(TimeoutError):
                    peer.recvfrom(100)

                # Close the HTTP client, then observe continued output.
                count = app.snapshot()["uart"]["ok"]
                until(lambda: app.snapshot()["uart"]["ok"] >= count + 4)
                peer.sendto(packet(seq=9, connected=False, protocol="none",
                                   vid="0000", pid="0000", addr=0), destination)
                until(lambda: app.snapshot()["pad"] == "OFF")
                self.assertFalse(app.snapshot()["uart"]["controls_valid"])

                carrier.clear()
                until(lambda: app.snapshot()["lan"] == "DOWN")
                self.assertEqual(sink.wire, encode(Frame()))
                peer.sendto(packet(seq=99, raw=xinput()), destination)
                until(lambda: app.snapshot()["counters"].get("link_drop"))
                carrier.set()
                until(lambda: app.snapshot()["lan"] == "UP")
                peer.sendto(packet(seq=1, raw=xinput()), destination)
                until(lambda: app.snapshot()["uart"]["controls_valid"])
                until(lambda: 1500 <= app.snapshot()["uart"]["udp_age_ms"] < 2000)
                self.assertEqual(app.snapshot()["udp"], "OK")
                self.assertFalse(app.snapshot()["uart"]["controls_valid"])
                until(lambda: app.snapshot()["udp"] == "TIMEOUT")
                self.assertEqual(sink.wire, encode(Frame()))
                peer.sendto(packet(seq=0, raw=xinput()), destination)
                until(lambda: app.snapshot()["uart"]["controls_valid"])
            self.assertIsNone(app.error)
            with self.assertRaises(OSError):
                http_state(config.monitor_port)

    def test_ack_disabled(self):
        with peer_socket() as peer:
            config = loop_config(peer.getsockname()[1], ack=False)
            with RunningReceiver(config, MemorySink()) as app:
                peer.sendto(packet(), (config.bind_ip, config.bind_port))
                until(lambda: app.snapshot()["seq"] == 1)
                with self.assertRaises(TimeoutError):
                    peer.recvfrom(100)

    def test_http_load_and_read_only(self):
        with peer_socket() as peer:
            config = loop_config(peer.getsockname()[1])
            with RunningReceiver(config, MemorySink()) as app:
                peer.sendto(packet(raw=xinput()), (config.bind_ip, config.bind_port))
                until(lambda: app.snapshot()["uart"]["controls_valid"])
                start = app.snapshot()["uart"]["ok"]
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as readers:
                    def fetch(_):
                        return http_state(config.monitor_port)["uart"]["ok"]

                    results = list(readers.map(fetch, range(80)))
                until(lambda: app.snapshot()["uart"]["ok"] >= start + 4)
                self.assertGreaterEqual(max(results), start)
                request = urllib.request.Request(state_url(config.monitor_port), data=b'{}', method="POST")
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    urllib.request.urlopen(request, timeout=1)
                self.assertEqual(rejected.exception.code, 501)
                self.assertEqual(app.snapshot()["seq"], 1)
            self.assertIsNone(app.error)

    def test_backlog_and_stale_queue_never_replay_controls(self):
        with peer_socket() as peer:
            config = loop_config(peer.getsockname()[1])
            with udp_socket(config) as udp:
                sink = MemorySink()
                app = Service(config, udp, Transmitter(sink, "SIMULATION"))
                destination = (config.bind_ip, config.bind_port)
                for seq in range(MAX_BATCH):
                    peer.sendto(packet(seq=seq, raw=xinput(high=0x10)), destination)
                app._drain()
                self.assertEqual(app.state.counts["queue_events"], 1)
                self.assertEqual(app.state.frame(app.clock() // 1_000_000), Frame())
                app._drain()
                self.assertFalse(app.discard)
                peer.sendto(packet(seq=99, raw=xinput()), destination)
                time.sleep(0.04)
                app._drain()
                self.assertGreaterEqual(app.state.counts["queue_drop"], 1)
                self.assertEqual(app.state.frame(app.clock() // 1_000_000), Frame())
                peer.sendto(packet(seq=0, raw=xinput()), destination)
                app._drain()
                self.assertFalse(app.state.frame(app.clock() // 1_000_000).controls_valid)
                self.assertEqual(app.state.counts["old"], 1)
                peer.sendto(packet(seq=MAX_BATCH, raw=xinput()), destination)
                app._drain()
                self.assertTrue(app.state.frame(app.clock() // 1_000_000).controls_valid)

    def test_transmit_errors_are_terminal(self):
        for outcome, key in ((25, "partial"), (0, "would_block"),
                             (BlockingIOError(11, "EAGAIN"), "would_block"),
                             (OSError(5, "device unavailable"), None), ("pending", "stall")):
            with self.subTest(outcome=outcome), peer_socket() as peer:
                class FaultSink(MemorySink):
                    attempts = 0
                    resyncs = 0

                    def pending(self):
                        return 1 if outcome == "pending" else 0

                    def write(self, data):
                        self.attempts += 1
                        if isinstance(outcome, OSError):
                            raise outcome
                        return outcome

                    def resync(self):
                        self.resyncs += 1

                sink = FaultSink()
                with RunningReceiver(loop_config(peer.getsockname()[1]), sink) as app:
                    until(lambda: app.error)
                    self.assertIsInstance(app.error, TxFault)
                    tx = app.snapshot()["uart"]
                    self.assertEqual(tx["errors"], 1)
                    self.assertEqual(tx["ok"], 0)
                    self.assertEqual(tx["output"], "UART TX FAULT")
                    if key:
                        self.assertEqual(tx[key], 1)
                    self.assertEqual(sink.resyncs, 1)
                    self.assertEqual(sink.attempts, int(outcome != "pending"))

    def test_no_burst_after_scheduler_delay(self):
        gaps = []
        began = []

        def probe(_):
            began.append(time.monotonic_ns())
            if len(began) == 1:
                time.sleep(0.041)
            if len(began) >= 2:
                gaps.append((began[-1] - began[-2]) / 1e6)

        with peer_socket() as peer:
            with RunningReceiver(loop_config(peer.getsockname()[1]), MemorySink(probe)) as app:
                until(lambda: len(gaps) >= 3)
                self.assertGreaterEqual(app.snapshot()["uart"]["skip"], 3)
        self.assertGreaterEqual(min(gaps), 7)

    def test_cli_configuration_occupancy_and_sigterm(self):
        with peer_socket() as peer, tempfile.TemporaryDirectory() as directory:
            config = loop_config(peer.getsockname()[1])
            file = Path(directory) / "local.toml"
            file.write_text("\n".join(f"{key} = {json.dumps(value)}"
                                       for key, value in dataclasses.asdict(config).items()))
            base = [sys.executable, "-m", "gamepad_receiver"]
            command = [*base, "--config", str(file)]
            with subprocess.Popen(command, cwd=ROOT, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as running:
                try:
                    until(lambda: running.poll() is not None or self._reachable(config.monitor_port))
                    self.assertIsNone(running.poll())
                    duplicate = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=3)
                    self.assertNotEqual(duplicate.returncode, 0)
                    self.assertIn(b"Address already in use", duplicate.stderr)
                    running.send_signal(signal.SIGTERM)
                    self.assertEqual(running.wait(3), 0)
                finally:
                    if running.poll() is None:
                        running.kill()
            with Monitor(config.monitor_port, lambda: {}) as occupied:
                duplicate = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=3)
                self.assertNotEqual(duplicate.returncode, 0)
                self.assertIn(b"Address already in use", duplicate.stderr)
                self.assertEqual(occupied.server_port, config.monitor_port)

            for bad in ('bind_ip = "0.0.0.0"', 'bind_port = true', 'unknown = 3',
                        'bind_ip = [', 'uart_device = "/dev/serial0"'):
                file.write_text(bad)
                result = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=3)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Receiver stopped", result.stderr)
            result = subprocess.run([*base, "--real-uart"], cwd=ROOT,
                                    capture_output=True, timeout=3)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"explicit wired", result.stderr)

    @staticmethod
    def _reachable(port):
        try:
            return bool(http_state(port))
        except OSError:
            return False

"""PiReceiver development monitor and explicit neutral receiver verification."""

import argparse
import os
import signal
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

from .config import Config
from .headless import PadSession, PtySink
from .monitor import Monitor
from .arduino_session import ArduinoSession
from .service import Service, udp_socket
from .uart_transport import MemorySink, SerialSink, Transmitter, UsbSink


def make_transmitter(config, real_uart, stack):
    if not real_uart:
        return Transmitter(MemorySink(), "SIMULATION")
    if config.uart_transport == "usb":
        sink = UsbSink(config.uart_device)
        mode = "REAL USB"
    else:
        sink = SerialSink(config.uart_device)
        mode = "REAL"
    stack.callback(sink.close)
    return Transmitter(sink, mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--real-uart", action="store_true")
    parser.add_argument("--real-usb", action="store_true")
    parser.add_argument("--ready-protocol", choices=["arduino-v1"])
    parser.add_argument("--verify-neutral", action="store_true", help="neutral-only receiver verification")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--arduino-pty-fd", type=int, help="ArduinoReady simulation on inherited PTY")
    modes.add_argument("--bench-pty-fd", type=int,
                        help="headless START/BACK simulation on an inherited PTY slave")
    args = parser.parse_args()
    bench = args.arduino_pty_fd is not None or args.bench_pty_fd is not None
    arduino = args.arduino_pty_fd is not None or args.real_usb
    stop = threading.Event()

    def stop_service(*_):
        stop.set()

    signal.signal(signal.SIGINT, stop_service)
    signal.signal(signal.SIGTERM, stop_service)
    service = None
    try:
        config = Config.load(args.config) if args.config else Config(bind_ip="127.0.0.1", peer_ip="127.0.0.1", interface="lo", ack=False)
        if bench and (args.real_usb or args.ready_protocol or config.interface != "lo"
                      or config.ack or config.uart_transport == "usb"):
            raise ValueError("bench requires simulation, loopback and ack=false")
        if args.real_uart or (args.ready_protocol and not args.real_usb):
            raise ValueError("only explicit wired receiver verification is supported")
        if args.verify_neutral and not arduino:
            raise ValueError("neutral verification requires ArduinoReady")
        if args.real_usb and (not args.config or not args.verify_neutral or
                              args.ready_protocol != "arduino-v1" or config.ack or
                              config.interface == "lo" or config.uart_transport != "usb" or
                              "REPLACE" in config.uart_device):
            raise ValueError("explicit wired USB config, ArduinoReady and neutral verification required")
        with ExitStack() as stack, ExitStack() as output:
            udp = None if arduino else stack.enter_context(udp_socket(config))
            monitor = stack.enter_context(Monitor(config.monitor_port, lambda: service.snapshot))
            if bench:
                fd = args.arduino_pty_fd if arduino else args.bench_pty_fd
                if not 3 <= fd < 2**31:
                    raise ValueError("invalid inherited fd")
                sink = PtySink(fd)
                os.close(fd)
                output.callback(sink.close)
                tx = Transmitter(sink, "BENCH PTY")
                session = ArduinoSession if arduino else PadSession
            else:
                tx = make_transmitter(config, args.real_usb, output)
                session = ArduinoSession if arduino else Service
            mode = tx.mode
            options = {"verify_neutral": args.verify_neutral} if arduino else {}
            service = session(config, udp, tx, **options)
            http = threading.Thread(target=monitor.serve_forever, kwargs={"poll_interval": 0.1},
                                    name="monitor", daemon=True)
            http.start()
            stack.callback(http.join)
            stack.callback(monitor.shutdown)
            print(f"{mode} · UDP {config.bind_ip}:{config.bind_port} · "
                  f"http://127.0.0.1:{config.monitor_port}/", flush=True)
            try:
                service.run(stop)
                if arduino:
                    reason = service.snapshot["communication"]["reason"]
                    print(f"Receiver stopped: {reason}", file=sys.stderr, flush=True)
            except (OSError, ValueError) as exc:
                if not arduino:
                    raise
                # Keep the terminal snapshot readable, without a live data path.
                print(f"Receiver stopped: {exc}", file=sys.stderr, flush=True)
                try:
                    output.close()
                except OSError as close_error:
                    print(f"Output close failed: {close_error}", file=sys.stderr, flush=True)
                stop.wait()
                return 1
    except (OSError, ValueError, TypeError, ImportError) as error:
        print(f"Receiver stopped: {error}", file=sys.stderr)
        if service is not None:
            counters = service.snapshot["uart"]
            print(f"UART TX ok={counters['ok']} skip={counters['skip']} "
                  f"errors={counters['errors']} partial={counters['partial']} "
                  f"would_block={counters['would_block']} stall={counters['stall']}",
                  file=sys.stderr)
        return 1
    finally:
        if service is not None:
            snapshot = service.snapshot
            if "pi_writes" in snapshot["uart"]:
                print(f"USB Pi writes={snapshot['uart']['pi_writes']} receiver accepted=UNKNOWN",
                      file=sys.stderr)
            counters = snapshot["counters"]
            if counters["queue_events"] or counters["uart_gap"]:
                recovery = snapshot["recovery"]
                print(f"Recovery state={recovery['state']} last_reason={recovery['reason']} "
                      f"rx_queue_events={counters['queue_events']} uart_gap={counters['uart_gap']}",
                      file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

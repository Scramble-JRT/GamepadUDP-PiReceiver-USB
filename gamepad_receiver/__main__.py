"""Run the practice receiver, with simulated UART unless explicitly selected."""

import argparse
import signal
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

from .config import Config
from .monitor import Monitor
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--real-uart", action="store_true")
    args = parser.parse_args()
    stop = threading.Event()

    def stop_service(*_):
        stop.set()

    signal.signal(signal.SIGINT, stop_service)
    signal.signal(signal.SIGTERM, stop_service)
    service = None
    try:
        config = Config.load(args.config) if args.config else Config()
        if args.real_uart and (args.config is None or config.interface == "lo"):
            raise ValueError("--real-uart requires an explicit wired LAN configuration")
        with ExitStack() as stack:
            udp = stack.enter_context(udp_socket(config))
            monitor = stack.enter_context(Monitor(config.monitor_port, lambda: service.snapshot))
            tx = make_transmitter(config, args.real_uart, stack)
            mode = tx.mode
            service = Service(config, udp, tx)
            http = threading.Thread(target=monitor.serve_forever, kwargs={"poll_interval": 0.1},
                                    name="monitor", daemon=True)
            http.start()
            stack.callback(http.join)
            stack.callback(monitor.shutdown)
            print(f"{mode} · UDP {config.bind_ip}:{config.bind_port} · "
                  f"http://127.0.0.1:{config.monitor_port}/", flush=True)
            service.run(stop)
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
                print(f"USB Pi writes={snapshot['uart']['pi_writes']} Mega accepted=UNKNOWN",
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

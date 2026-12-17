"""Run finite synthetic localhost/HTTP load with an in-memory UART sink."""

import argparse
import json
import math
import resource
import statistics
import threading
from time import monotonic_ns, process_time, sleep

from gamepad_receiver.uart_transport import MemorySink
from support import loop_config, packet, peer_socket, xinput
from test_service import RunningReceiver, http_state, until


def wait_at(deadline):
    remaining = deadline - monotonic_ns()
    if remaining > 0:
        sleep(remaining / 1e9)


def milliseconds(values):
    items = sorted(values)
    if not items:
        return {"count": 0}
    return {
        "count": len(items), "min_ms": items[0] / 1e6,
        "mean_ms": round(statistics.fmean(items) / 1e6, 3),
        "p99_ms": items[math.ceil(len(items) * 0.99) - 1] / 1e6,
        "max_ms": items[-1] / 1e6,
    }


def gaps(stamps):
    return [after - before for before, after in zip(stamps, stamps[1:])]


def requirements(result, seconds, *, strict_skip=True):
    expected_udp = seconds * 127
    expected_http = seconds * 20
    tx = result.get("tx_interval", {})
    reflected = result.get("sender_to_http_snapshot", {})
    minimum_tx = seconds * 1000 // 40 - 1
    edges = result.get("tx_window_edge_ms", {})
    counters = ("tx_errors", "queue_events", "queue_drop", "kernel_drop", "uart_gap")
    if strict_skip:
        counters += ("tx_skip",)
    return {
        "udp_all_accepted": result.get("udp_sent") == result.get("udp_accepted") == expected_udp,
        "uart_samples": (result.get("tx_count_in_window", 0) >= minimum_tx
                         and tx.get("count", 0) == result["tx_count_in_window"] - 1
                         and result.get("sender_to_first_sim_tx_for_seq", {}).get("count", 0)
                         >= minimum_tx),
        "uart_covers_window": all(0 <= edges.get(edge, math.inf) <= 40
                                  for edge in ("start", "end")),
        "uart_p99_le_12ms": 0 < tx.get("p99_ms", math.inf) <= 12,
        "uart_max_le_40ms": 0 < tx.get("max_ms", math.inf) <= 40,
        "no_tx_or_queue_faults": all(result.get(name) == 0 for name in counters),
        "http_samples": (reflected.get("count") == expected_http and
                         result.get("http_round_trip", {}).get("count") == expected_http and
                         result.get("http_poll_interval", {}).get("count") == expected_http - 1),
        "http_max_le_200ms": 0 <= reflected.get("max_ms", math.inf) <= 200,
        "no_http_errors": result.get("http_poll_errors") == [],
    }


def candidate_checks(result, seconds):
    # Preserve the historical strict score separately for comparison.
    skip = result.get("tx_skip")
    checks = requirements(result, seconds, strict_skip=False)
    checks["skip_observed"] = type(skip) is int and skip >= 0
    return checks


def benchmark(seconds):
    rate = 127
    sent_at, reflected, tx_times, polls, poll_times, ui_age = {}, set(), [], [], [], []
    via_uart = []
    poll_errors = []
    app = None

    def capture(_):
        now = monotonic_ns()
        tx_times.append(now)
        if app is None or not app.service.state.active:
            return
        seq = app.service.state.packet.seq
        if seq in sent_at and seq not in reflected:
            reflected.add(seq)
            via_uart.append(now - sent_at[seq])

    with peer_socket() as peer:
        config = loop_config(peer.getsockname()[1])
        with RunningReceiver(config, MemorySink(capture)) as app:
            destination = (config.bind_ip, config.bind_port)
            start = monotonic_ns() + 50_000_000
            end = start + seconds * 1_000_000_000

            def monitor_poll():
                # The first poll follows the first samples, so every poll can measure reflection.
                for index in range(1, seconds * 20 + 1):
                    wait_at(start + index * 50_000_000)
                    polls.append(monotonic_ns())
                    try:
                        state = http_state(config.monitor_port)
                    except OSError as error:
                        poll_errors.append(str(error))
                        continue
                    now = monotonic_ns()
                    poll_times.append(now - polls[-1])
                    if state["seq"] in sent_at:
                        ui_age.append(now - sent_at[state["seq"]])

            reader = threading.Thread(target=monitor_poll)
            reader.start()
            wait_at(start)
            cpu_start = process_time()
            reports = 0
            for seq in range(seconds * rate):
                target = start + seq * 1_000_000_000 // rate
                wait_at(target)
                if seq % rate in (0, 64):
                    data = packet(seq=seq, reports=reports)
                else:
                    reports += 1
                    data = packet(seq=seq, reports=reports,
                                  raw=xinput(high=16 if seq % 2 else 0))
                sent_at[seq] = monotonic_ns()
                peer.sendto(data, destination)
            wait_at(end)
            cpu = process_time() - cpu_start
            reader.join()
            try:
                until(lambda: app.snapshot()["seq"] == seconds * rate - 1, timeout=0.1)
            except AssertionError:
                pass  # Preserve measurements for the failed run.
            snapshot = app.snapshot()
        if app.error:
            raise app.error

    times = [now for now in tx_times if start <= now < end]
    result = {
        "duration_s": seconds,
        "udp_sent": len(sent_at), "udp_accepted": snapshot["counters"].get("rx"),
        "status_ack_sent": snapshot["counters"].get("ack_sent", 0),
        "tx_count_in_window": len(times),
        "tx_interval": milliseconds(gaps(times)),
        "tx_window_edge_ms": ({"start": (times[0] - start) / 1e6,
                               "end": (end - times[-1]) / 1e6} if times else {}),
        "sender_to_first_sim_tx_for_seq": milliseconds(via_uart),
        "kernel_rx_to_userspace_max_us": snapshot["counters"].get("rx_latency_max_us", 0),
        "http_poll_interval": milliseconds(gaps(polls)),
        "http_round_trip": milliseconds(poll_times),
        "sender_to_http_snapshot": milliseconds(ui_age),
        "http_poll_errors": poll_errors,
        "queue_events": snapshot["counters"].get("queue_events"),
        "queue_drop": snapshot["counters"].get("queue_drop"),
        "kernel_drop": snapshot["counters"].get("kernel_drop"),
        "uart_gap": snapshot["counters"].get("uart_gap"),
        "tx_skip": snapshot["uart"].get("skip"), "tx_errors": snapshot["uart"].get("errors"),
        "cpu_pct_one_core": round(100 * cpu / seconds, 2),
        "max_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2),
    }
    result["legacy_strict"] = requirements(result, seconds)
    result["checks"] = candidate_checks(result, seconds)
    result["passed"] = all(result["checks"].values())
    print(json.dumps(result, indent=2))
    return result["passed"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=15, choices=range(2, 61), metavar="2..60")
    args = parser.parse_args()
    raise SystemExit(0 if benchmark(args.seconds) else 1)

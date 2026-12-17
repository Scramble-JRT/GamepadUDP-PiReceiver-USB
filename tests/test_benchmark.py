import copy
import unittest

from benchmark import requirements, candidate_checks


class BenchmarkRequirementsTests(unittest.TestCase):
    def setUp(self):
        self.result = {
            "udp_sent": 3810, "udp_accepted": 3810,
            "tx_count_in_window": 3600, "tx_interval": {"count": 3599, "p99_ms": 12, "max_ms": 40},
            "tx_window_edge_ms": {"start": 6, "end": 5},
            "sender_to_first_sim_tx_for_seq": {"count": 3599},
            "tx_skip": 0, "tx_errors": 0, "queue_events": 0, "queue_drop": 0, "kernel_drop": 0,
            "uart_gap": 0, "sender_to_http_snapshot": {"count": 600, "max_ms": 200},
            "http_round_trip": {"count": 600}, "http_poll_interval": {"count": 599},
            "http_poll_errors": [],
        }

    def test_candidate_observes_skip_and_keeps_faults(self):
        data = self.result | {"tx_skip": 1}
        self.assertTrue(all(candidate_checks(data, 30).values()))
        for key in ("tx_errors", "uart_gap", "kernel_drop", "queue_events", "queue_drop"):
            self.assertFalse(all(candidate_checks(data | {key: 1}, 30).values()))
        del data["tx_skip"]
        self.assertFalse(all(candidate_checks(data, 30).values()))

    def test_exact_limits_pass_and_overages_fail(self):
        self.assertTrue(all(requirements(self.result, 30).values()))
        for section, name, value, key in (
                ("tx_interval", "p99_ms", 12.000001, "uart_p99_le_12ms"),
                ("tx_interval", "max_ms", 40.000001, "uart_max_le_40ms"),
                ("sender_to_http_snapshot", "max_ms", 200.000001, "http_max_le_200ms")):
            with self.subTest(name=name):
                changed = copy.deepcopy(self.result)
                changed[section][name] = value
                self.assertFalse(requirements(changed, 30)[key])

    def test_missing_and_incomplete_measurements_fail(self):
        for field in ("tx_interval", "tx_window_edge_ms", "http_round_trip", "http_poll_errors", "tx_skip", "uart_gap"):
            with self.subTest(field=field):
                changed = self.result.copy()
                del changed[field]
                self.assertFalse(all(requirements(changed, 30).values()))
        for field, value in (("tx_count_in_window", 0), ("udp_accepted", 3809), ("tx_skip", 1),
                             ("http_poll_errors", ["timeout"]), ("queue_drop", 1)):
            with self.subTest(field=field):
                changed = self.result | {field: value}
                self.assertFalse(all(requirements(changed, 30).values()))

import json
import unittest

from gamepad_receiver.link_state import LinkState
from gamepad_receiver.packet import UINT32_MAX, ack, forward, parse
from gamepad_receiver.uart_frame import Frame
from support import packet, xinput


class PacketTests(unittest.TestCase):
    def test_v3_input_status_and_ack(self):
        raw = bytes(range(64))
        self.assertEqual(parse(packet(raw=raw, addr=127, ep=15)).raw, raw)
        status = parse(packet(seq=0x01020304, ms=0x05060708))
        self.assertEqual(status.raw, b"")
        self.assertEqual(ack(status), b"GPACK001\x01\x02\x03\x04\x05\x06\x07\x08")

    def test_datagram_length(self):
        data = packet(raw=bytes(64))
        for size in range(765, 770):
            with self.subTest(size=size):
                padded = data.ljust(size, b" ")
                if size <= 768:
                    self.assertEqual(parse(padded).raw, bytes(64))
                else:
                    with self.assertRaises(ValueError):
                        parse(padded)

    def test_invalid_datagrams(self):
        base = packet()
        malformed = [base[:-1], base + b"\0", b"[]", b"\xff", b"",
                     base.replace(b'"seq":1', b'"seq":1,"seq":1'),
                     base.replace(b'"seq":1,', b''), base.replace(b'"seq"', b'"se\\u0071"'),
                     base.replace(b'"seq":1', b'"seq":01'), base.replace(b'"seq":1', b'"seq":-0'),
                     base.replace(b'"seq":1', b'"seq":NaN'), base.replace(b'"seq":1', b'"seq":Infinity'),
                     base.replace(b'"seq":1', b'"seq":-Infinity'),
                     base.replace(b'"seq":1', b'"seq":1e0')]
        for changes in (
            {"v": 1}, {"v": 2}, {"v": True}, {"type": "other"}, {"protocol": "XInput"},
            {"seq": False}, {"ms": 2**32}, {"reports": -1}, {"dropped": 1.0},
            {"vid": "0x10"}, {"pid": "123"}, {"addr": 0}, {"addr": 128}, {"ep": 16},
            {"connected": 1}, {"connected": False}, {"protocol": "none"},
            {"ep": 1}, {"raw": "00"}, {"user_valid": "false"}, {"user_age_ms": 0},
            {"user_raw": "FF" + "00" * 31}, {"user_raw": ""}, {"extra": 0},
        ):
            malformed.append(json.dumps(json.loads(base) | changes).encode())
        for changes in ({"ep": 0}, {"raw": ""}, {"raw": "1"}, {"raw": "1G"},
                        {"raw": " 1"}, {"raw": "00" * 65}):
            malformed.append(json.dumps(json.loads(packet(raw=b"x")) | changes).encode())
        for data in malformed:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    parse(data)

    def test_seq_comparison(self):
        self.assertTrue(forward(0, UINT32_MAX))
        self.assertTrue(forward(0x7FFFFFFF, 0))
        for current, previous in ((7, 7), (4, 5), (0x80000000, 0), (UINT32_MAX, 0)):
            self.assertFalse(forward(current, previous))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.state = LinkState()
        self.state.set_link(True, 0)

    def receive(self, now, **changes):
        return self.state.accept(parse(packet(**changes)), now)

    def test_seq_wrap_duplicate_reverse_and_restart(self):
        self.assertTrue(self.receive(0, seq=UINT32_MAX))
        self.assertTrue(self.receive(10, seq=0))
        self.assertFalse(self.receive(11, seq=0))
        self.assertFalse(self.receive(1999, seq=UINT32_MAX))
        self.assertEqual(self.state.frame(2009).udp_age_ms, 1999)
        self.assertEqual(self.state.frame(2010), Frame())
        self.assertTrue(self.receive(2010, seq=UINT32_MAX, raw=xinput()))

    def test_lan_down_clears_session(self):
        self.receive(0, seq=50, raw=xinput())
        self.state.set_link(False, 1)
        self.assertEqual(self.state.frame(1), Frame())
        self.assertFalse(self.receive(1, seq=1, raw=xinput()))
        self.state.set_link(True, 2)
        self.assertTrue(self.receive(2, seq=1, raw=xinput()))
        self.assertTrue(self.state.frame(2).controls_valid)

    def test_xinput_still_and_udp_boundaries(self):
        self.receive(0, raw=xinput(high=0x10))
        for now, seq in ((500, 2), (1000, 3), (1500, 4), (2000, 5)):
            self.assertTrue(self.receive(now, seq=seq))
            self.assertTrue(self.state.frame(now).controls_valid)
        self.assertEqual(self.state.snapshot(2000, self.state.frame(2000))["pad"], "LAST")
        self.assertTrue(self.state.frame(3499).controls_valid)
        self.assertEqual(self.state.frame(3500), Frame(1500))
        self.assertEqual(self.state.frame(3999), Frame(1999))
        self.assertEqual(self.state.frame(4000), Frame())

    def test_hid_stale_boundary(self):
        raw = bytes((1, 128, 128, 128, 128, 8, 0, 0, 0, 0))
        self.receive(0, protocol="hid", raw=raw)
        self.receive(500, seq=2, protocol="hid")
        self.assertTrue(self.state.frame(999).controls_valid)
        self.assertFalse(self.state.frame(1000).controls_valid)
        self.assertEqual(self.state.snapshot(1000, self.state.frame(1000))["pad"], "HID STALE")
        self.receive(1001, seq=3, protocol="hid", raw=raw)
        self.assertTrue(self.state.frame(1001).controls_valid)

    def test_independent_user_age_and_disconnected(self):
        offline = dict(connected=False, protocol="none", vid="0000", pid="0000", addr=0)
        self.receive(0, **offline, user_valid=True, user_age_ms=250, user_raw="FE" * 32)
        self.assertFalse(self.state.frame(749).connected)
        self.assertEqual(self.state.frame(749).user, bytes((0xFE,)) * 32)
        self.assertFalse(self.state.frame(750).user_valid)
        self.receive(751, seq=2, **offline, user_valid=True, user_age_ms=UINT32_MAX)
        self.assertEqual(self.state.snapshot(752, self.state.frame(752))["user_age_ms"], UINT32_MAX)
        self.receive(753, seq=3, **offline)
        self.assertIsNone(self.state.snapshot(753, self.state.frame(753))["user_age_ms"])

    def test_reports_loss_endpoint_decode_failure_identity_and_recovery(self):
        self.receive(0, reports=UINT32_MAX, raw=xinput())
        self.receive(1, seq=2, reports=0)
        self.assertFalse(self.state.frame(1).controls_valid)
        self.receive(2, seq=3, reports=1, raw=xinput(), ep=2)
        self.assertFalse(self.state.frame(2).controls_valid)
        self.assertEqual(self.state.last_decode, 0)
        self.receive(3, seq=4, reports=2, raw=b"x")
        self.assertEqual(self.state.counts["rej"], 2)
        self.receive(4, seq=5, reports=3, raw=xinput())
        self.assertTrue(self.state.frame(4).controls_valid)
        self.receive(5, seq=6, addr=2)
        self.assertFalse(self.state.frame(5).controls_valid)
        self.assertFalse(self.state.raw)
        self.receive(6, seq=7, addr=2, raw=xinput(), ep=2)
        self.assertTrue(self.state.frame(6).controls_valid)

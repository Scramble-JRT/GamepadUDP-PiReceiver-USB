import random
import unittest

from gamepad_receiver.link_state import LinkState
from gamepad_receiver.packet import UINT32_MAX, ack, parse
from gamepad_receiver.report import Controls
from gamepad_receiver.uart_frame import Frame, crc16, encode
from support import oracle, packet, xinput


class ReferenceTests(unittest.TestCase):
    def test_crc(self):
        self.assertEqual(crc16(b"123456789"), 0x29B1)
        self.assertEqual(oracle(["C 0 313233343536373839"]), [str(0x29B1)])

    def test_frames_against_cpp(self):
        rng = random.Random(20261122)
        vectors = [
            Frame(age, bool(flags & 1), bool(flags & 2), bool(flags & 4),
                  Controls(mask, (0, 128, 255, 1, 127, 255)), bytes(range(32)))
            for age in (0, 999, 1000, 1499, 1500, 1999, 65535)
            for flags in range(8)
            for mask in (0, UINT32_MAX, *(1 << bit for bit in range(18)))
        ]
        vectors += [
            Frame(1, True, True, True, Controls(rng.getrandbits(32),
                  tuple(rng.randbytes(6))), rng.randbytes(32))
            for _ in range(128)
        ]
        commands = []
        for frame in vectors:
            flags = frame.connected | (frame.controls_valid << 1) | (frame.user_valid << 2)
            args = (frame.udp_age_ms, flags, frame.controls.buttons,
                    *frame.controls.axes, frame.user.hex())
            commands.append("E " + " ".join(map(str, args)))
        golden = oracle(commands)
        self.assertEqual(len(golden), len(vectors))
        for index, (frame, expected) in enumerate(zip(vectors, golden, strict=True)):
            with self.subTest(index=index):
                wire = encode(frame)
                self.assertEqual(len(wire), 50)
                self.assertNotIn(0, wire[:-1])
                self.assertEqual(wire, bytes.fromhex(expected))

    def test_cpp_parser_v3_grammar(self):
        base = packet(raw=xinput())
        samples = [base.ljust(size) for size in range(765, 770)]
        samples += [packet(vid="ABcd", user_valid=True, user_age_ms=UINT32_MAX),
                    packet(v=2), packet(ep=1), packet(addr=128), packet(seq=-1),
                    base.replace(b'"v":3', b'"v":3,"v":3'),
                    base.replace(b'"v":3', b'"v":3.0'),
                    base.replace(b'"v":3', b'"v":true'),
                    base.replace(b'"v"', b'"\\u0076"'),
                    base.replace(b'"dropped":0', b'"dropped":-0')]
        expected = []
        for data in samples:
            try:
                parse(data)
            except ValueError:
                expected.append("0")
            else:
                expected.append("1")
        self.assertEqual(oracle([f"V 0 {data.hex()}" for data in samples]), expected)

    def test_cpp_receiver_and_forwarder_state_sequence(self):
        state = LinkState()
        commands = []
        expected = []

        def link(now, up):
            state.set_link(up, now)
            commands.append(f"L {now} {int(up)}")
            expected.append("OK")

        def receive(now, **values):
            data = packet(**values)
            p = parse(data)
            accepted = state.accept(p, now)
            commands.append(f"P {now} {data.hex()}")
            expected.append(ack(p).hex() if accepted and p.type == "status" else str(int(accepted)))
            frame(now)

        def frame(now):
            commands.append(f"F {now}")
            expected.append(encode(state.frame(now)).hex())

        link(0, True)
        frame(0)
        receive(0, seq=UINT32_MAX, reports=UINT32_MAX, raw=xinput(high=0x10))
        receive(500, seq=0, reports=UINT32_MAX, user_valid=True, user_age_ms=57, user_raw="09" * 32)
        receive(501, seq=0, reports=0)
        receive(502, seq=UINT32_MAX, reports=0)
        frame(1442)
        frame(1443)
        frame(1999)
        frame(2000)
        frame(2499)
        frame(2500)
        receive(2500, seq=1, reports=UINT32_MAX, raw=xinput())
        receive(2501, seq=2, reports=0)
        receive(2502, seq=3, reports=1, raw=xinput(), ep=2)
        receive(2503, seq=4, reports=2, raw=b"\0" * 64)
        receive(2504, seq=5, reports=3, raw=xinput())
        link(2505, False)
        frame(2505)
        receive(2506, seq=1, raw=xinput())
        link(2600, True)

        axes_values = (-32768, -32767, -258, -257, -256, -255, -1, 0, 1, 255, 256, 257, 32766, 32767)
        now, seq = 2601, 1
        for prefix, padding in ((b"", 6), (b"", 0), (b"\xff", 0), (b"\xff\xff", 16)):
            for value in axes_values:
                receive(now, seq=seq, reports=seq,
                        raw=xinput(low=15, high=255, lt=1, rt=255,
                                   axes=(value,) * 4, prefix=prefix, padding=padding))
                now, seq = now + 1, seq + 1
        for low, high, lt, rt in (
                *((1 << bit, 0, 0, 0) for bit in range(8)),
                *((0, 1 << bit, 0, 0) for bit in range(8)),
                (0, 0, 1, 0), (0, 0, 0, 1)):
            receive(now, seq=seq, reports=seq, raw=xinput(low, high, lt, rt))
            now, seq = now + 1, seq + 1

        hid_reports = [bytes((1, 0, 128, 255, 129, hat, 0, 0, 1, 255)) for hat in range(9)]
        for bit in range(14):
            flags = 1 << bit
            hid_reports.append(bytes((1, 255, 128, 0, 127, (flags & 15) << 4 | 8,
                                      flags >> 4 & 255, flags >> 12, 0, 255)))
        for raw in hid_reports:
            receive(now, seq=seq, reports=seq, protocol="hid", addr=2, ep=4, raw=raw)
            now, seq = now + 1, seq + 1
        receive(now + 499, seq=seq, reports=seq - 1, protocol="hid", addr=2)
        frame(now + 998)
        frame(now + 999)
        receive(now + 1000, seq=seq + 1, reports=seq, connected=False,
                protocol="none", addr=0, vid="0000", pid="0000",
                user_valid=True, user_age_ms=5, user_raw="FF" * 32)

        self.assertEqual(oracle(commands), expected)

    def test_cielo_watchdog_and_stream_resync(self):
        frame = Frame(1499, True, True, True, Controls(32, (7, 2, 3, 4, 0, 255)),
                      bytes(range(32)))
        wire = encode(frame)
        self.assertEqual(oracle([
            f"D 0 {wire[:17].hex()}", f"D 1 {(bytes(1) + wire).hex()}",
            "T 2", "T 100", "T 101",
        ], mega=True), [
            "0 0 0 0 0 65535 0 128", "1 1 1 1 1 1499 32 7",
            "0 1 0 0 0 1500 0 128", "0 1 0 0 0 1598 0 128", "0 0 0 0 0 1599 0 128",
        ])
        corrupt = bytearray(wire)
        corrupt[5] ^= 1
        self.assertEqual(oracle([f"D 0 {corrupt.hex()}", f"D 1 {wire.hex()}"], mega=True)[0],
                         "0 0 0 0 0 65535 0 128")

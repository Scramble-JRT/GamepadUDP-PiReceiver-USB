"""Only fake serial and injected sysfs/OS calls. Never open a real TTY."""
import unittest
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path
import stat
import termios

from gamepad_receiver.__main__ import make_transmitter
from gamepad_receiver.config import Config
from gamepad_receiver.service import Service
from gamepad_receiver.uart_frame import Frame, Controls, encode
from gamepad_receiver.uart_transport import MemorySink, TxFault, UsbSink
from support import ROOT, packet, xinput

ID = "/dev/serial/by-id/usb-Arduino_Mega_mock-if00"
NODE = "/dev/ttyACM9"
USB = Config(uart_transport="usb", uart_device=ID)
TARGET = (NODE, 42, 100)
MOD = "gamepad_receiver.uart_transport."
KEY = Frame(0, True, True, True, Controls(64, (0, 128, 255, 1, 2, 3)), bytes(range(32)))


@contextmanager
def port(targets=(TARGET, TARGET), busy=1, transport_only=False):
    with ExitStack() as s:
        if transport_only:  # Test raw wire encoding / syscall faults after permission.
            s.enter_context(patch.object(UsbSink, "before_write", return_value=None))
        s.enter_context(patch.object(UsbSink, "_target", side_effect=targets))
        fake_os = s.enter_context(patch(MOD+"os"))
        fake_os.access.return_value = True
        fake_os.R_OK, fake_os.W_OK = 4, 2
        paths = s.enter_context(patch(MOD+"Path"))
        paths.return_value.read_text.return_value = "tty1"
        processes = s.enter_context(patch(MOD+"subprocess"))
        processes.run.return_value.returncode = busy
        open_port = s.enter_context(patch("serial.Serial"))
        device = open_port.return_value
        device.fileno.return_value = 123
        device.out_waiting = 0
        ioctl = s.enter_context(patch(MOD+"fcntl.ioctl"))
        s.enter_context(patch(MOD+"os.fstat", return_value=SimpleNamespace(st_rdev=42, st_ino=100)))
        write = s.enter_context(patch(MOD+"os.write", return_value=50))
        yield s, open_port, device, ioctl, write


class UsbTests(unittest.TestCase):
    def test_config(self):
        self.assertEqual(Config.load(ROOT/"config.example.toml"), Config())
        self.assertEqual(Config.load(ROOT/"config.loopback.toml").uart_transport, "gpio")
        for transport, path in (("auto", ID), ("usb", "/dev/ttyAMA0"),
                                ("gpio", ID), ("usb", "/dev/ttyACM0"),
                                ("usb", ID+"/../x"), ("usb", ""), ("usb", 7)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                Config(uart_transport=transport, uart_device=path)
        with self.assertRaises(ValueError):
            Config(uart_transport="usb")

    def test_only_gpio_or_simulated(self):
        with patch("gamepad_receiver.__main__.UsbSink") as usb, \
             patch("gamepad_receiver.__main__.SerialSink") as gpio, ExitStack() as s:
            sim = make_transmitter(USB, False, s)
            self.assertIsInstance(sim.sink, MemorySink)
            sim.send(lambda t: KEY)
            self.assertEqual(sim.sink.wire, encode(KEY))
            gpio.assert_not_called()
            gpio.return_value.pending.return_value = 0
            gpio.return_value.write.return_value = 50
            real = make_transmitter(Config(), True, s)
            real.send(lambda t: KEY)
            gpio.assert_called_once_with("/dev/ttyAMA0")
            gpio.return_value.write.assert_called_once_with(encode(KEY))
            usb.assert_not_called()

    def test_target(self):
        # Fake both by-id and sysfs. Real Path.resolve/stat never run.
        with patch.object(Path,"resolve",side_effect=[Path(NODE),Path("/fake/cdc_acm")]), \
             patch.object(Path,"is_symlink",return_value=True), \
             patch.object(Path,"stat",return_value=SimpleNamespace(st_mode=stat.S_IFCHR,st_rdev=42,st_ino=100)):
            self.assertEqual(UsbSink._target(Path(ID)),TARGET)
        for node in ("/dev/ttyAMA0", "/dev/ttyACMbad", "/tmp/ttyACM0"):
            with patch.object(Path,"resolve",return_value=Path(node)), \
                 patch.object(Path,"is_symlink",return_value=True), self.assertRaises(OSError):
                UsbSink._target(Path(ID))

    def test_usb_wire_and_exclusive(self):
        with patch("gamepad_receiver.__main__.SerialSink") as gpio, port(transport_only=True) as (s,op,d,io,w):
            tx = make_transmitter(USB, True, s)
            op.assert_called_once_with(NODE, baudrate=250000, bytesize=8, parity="N",
                                      stopbits=1, timeout=0, write_timeout=0, exclusive=True,
                                      xonxoff=False, rtscts=False, dsrdtr=False)
            io.assert_called_once_with(123, termios.TIOCEXCL)
            frames = [Frame(), KEY, Frame(1499, True, True), Frame(1500, True, True)]
            for f in frames:
                tx.send(lambda t: f)
            wires = [call.args[1] for call in w.call_args_list]
            self.assertEqual(wires, [encode(f) for f in frames])
            self.assertTrue(all(len(x)==50 and x[-1]==0 for x in wires))
            gpio.assert_not_called()
            d.read.assert_not_called()
            snapshot = tx.snapshot(KEY)
            self.assertEqual(snapshot["pi_writes"],4)
            self.assertIsNone(snapshot["mega_accepted"])
        d.close.assert_called_once()

    def test_busy_and_replaced(self):
        with patch("gamepad_receiver.__main__.SerialSink") as gpio:
            with port(busy=0) as (s,op,d,io,w), self.assertRaises(OSError):
                make_transmitter(USB, True, s)
            op.assert_not_called()
            with port((TARGET, (NODE,42,101))) as (s,op,d,io,w), self.assertRaises(OSError):
                make_transmitter(USB, True, s)
            d.close.assert_called_once()
            w.assert_not_called()
            gpio.assert_not_called()

    def test_fault_is_terminal_without_delimiter_or_replay(self):
        for fault in ("pending", "queue-error", 0, 49, BlockingIOError(), OSError("gone")):
            with self.subTest(fault=fault), port(transport_only=True) as (s,op,d,io,w):
                tx = make_transmitter(USB, True, s)
                if fault=="pending":
                    d.out_waiting=1
                elif fault=="queue-error":
                    with patch.object(tx.sink, "pending", side_effect=OSError("queue")):
                        with self.assertRaises(TxFault): tx.send(lambda t: KEY)
                    w.assert_not_called()
                    self.assertEqual(tx.errors,1)
                    continue
                elif isinstance(fault,Exception):
                    w.side_effect=fault
                else:
                    w.return_value=fault
                with self.assertRaisesRegex(TxFault,"USB TX failed"):
                    tx.send(lambda t: KEY)
                self.assertEqual(tx.success,0)
                self.assertEqual(tx.errors,1)
                d.reset_output_buffer.assert_called_once()
                d.close.assert_called_once()
                d.out_waiting=0
                w.side_effect=None
                w.return_value=50
                prepare=Mock()
                with self.assertRaisesRegex(TxFault,"latched"): tx.send(prepare)
                prepare.assert_not_called()
                self.assertEqual(w.call_count, int(fault!="pending"))
                if w.called: w.assert_called_once_with(123, encode(KEY))
                op.assert_called_once()

    def test_service_restart_locked_even_with_input(self):
        for with_input in (True, False):
            with port() as (s,op,d,io,w):
                tx = make_transmitter(USB,True,s)
                tx.clock = lambda:10000000
                svc = Service(USB,Mock(),tx,link=lambda:True,clock=tx.clock)
                if with_input:
                    from gamepad_receiver.packet import parse
                    svc.state.accept(parse(packet(raw=xinput(high=0x40))),10)
                with self.assertRaisesRegex(TxFault,"locked"):
                    svc._send()
                w.assert_not_called()

    def test_full_wire_vector_set(self):
        from test_cpp import ReferenceTests
        def emit(frame):
            tx.send(lambda t: frame)
            return w.call_args.args[1]
        with port(transport_only=True) as (s,op,d,io,w):
            tx=make_transmitter(USB, True, s)
            with patch("test_cpp.encode", side_effect=emit):
                ReferenceTests("test_frames_against_cpp").test_frames_against_cpp()
            self.assertEqual(tx.success,1248)
            self.assertEqual(w.call_count,1248)
            self.assertTrue(all(len(c.args[1]) == 50 for c in w.call_args_list))

    def test_usb_cannot_bypass_real_flag_or_loopback_guard(self):
        import tempfile
        from gamepad_receiver.__main__ import main
        with tempfile.TemporaryDirectory() as tmp:
            cfg=Path(tmp)/"test.toml"
            cfg.write_text((ROOT/"config.loopback.toml").read_text()+
                           f'\nuart_transport = "usb"\nuart_device = "{ID}"\n')
            self.assertEqual(Config.load(cfg).uart_device,ID)
            with patch("sys.argv",["app","--config",str(cfg),"--real-uart"]), \
                 patch("signal.signal"), patch("serial.Serial") as op, \
                 patch("gamepad_receiver.__main__.udp_socket") as udp, patch("sys.stderr"):
                self.assertEqual(main(),1)
                op.assert_not_called()
                udp.assert_not_called()

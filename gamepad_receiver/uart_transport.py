"""One nonblocking frame write per period. A failed write latches a fault."""

import fcntl
import os
import stat
import subprocess
import termios
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import CLOCK_BOOTTIME, clock_gettime_ns

from .uart_frame import encode

BAUD = 250000
PERIOD_NS = 8_000_000
WATCHDOG_NS = 100_000_000
# BOOTTIME remains monotonic and includes suspend, so sleep cannot renew input.
clock_ns = partial(clock_gettime_ns, CLOCK_BOOTTIME)


class MemorySink:
    """Record only the last frame by default, with an optional probe for tests."""

    def __init__(self, probe=None):
        self.wire = None
        self.probe = probe

    def pending(self):
        return 0

    def write(self, data):
        self.wire = data
        if self.probe:
            self.probe(data)
        return len(data)

    def resync(self):
        pass


class SerialSink:
    def __init__(self, device):
        # The Pi 5 header uses RP1 UART0. Reject the separate debug UART.
        node = Path("/sys/class/tty", Path(device).name, "device/of_node").resolve(strict=True)
        if (Path(device).is_symlink() or node.parts[-2:] != ("rp1", "serial@30000")
                or not stat.S_ISCHR(os.stat(device).st_mode)):
            raise OSError(f"{device} is not the Pi 5 RP1 header UART0")
        self._open(device)

    def _open(self, device):
        from serial import Serial

        if not os.access(device, os.R_OK | os.W_OK):
            raise PermissionError(f"read/write access required: {device}")
        consoles = Path("/sys/class/tty/console/active").read_text().split()
        if Path(device).name in consoles:
            raise OSError(f"{device} is an active console")
        try:
            busy = subprocess.run(["fuser", "-s", device], timeout=2, check=False)
        except subprocess.TimeoutExpired as error:
            raise OSError(f"UART occupancy check timed out: {device}") from error
        if busy.returncode != 1:
            raise OSError(f"{device} is busy or occupancy check failed")
        self.serial = Serial(device, baudrate=BAUD, bytesize=8, parity="N",
                             stopbits=1, timeout=0, write_timeout=0, exclusive=True,
                             xonxoff=False, rtscts=False, dsrdtr=False)
        try:
            fcntl.ioctl(self.serial.fileno(), termios.TIOCEXCL)
        except OSError:
            self.serial.close()
            raise

    def pending(self):
        return self.serial.out_waiting

    def write(self, data):
        # pySerial 3.5 retries EAGAIN even with write_timeout=0 on POSIX.
        # Its fd is already configured and opened O_NONBLOCK.
        return os.write(self.serial.fileno(), data)

    def resync(self):
        # Discard pending bytes and send a single delimiter if still possible.
        # This sink is closed after a fault and is never reopened automatically.
        try:
            self.serial.reset_output_buffer()
            self.write(b"\0")
        except OSError:
            pass

    def close(self):
        self.serial.close()


class UsbSink(SerialSink):
    """One configured Mega CDC ACM port. Never scan or fall back to GPIO."""

    def before_write(self):
        raise TxFault("USB output locked: no active session")

    def write(self, data):
        self.before_write()
        return super().write(data)

    @staticmethod
    def _target(alias):
        node = alias.resolve(strict=True)
        if (not alias.is_symlink() or node.parent != Path("/dev")
                or not node.name.startswith("ttyACM") or not node.name[6:].isdigit()):
            raise OSError(f"{alias} is not a USB ACM link")
        info = node.stat()
        driver = Path("/sys/class/tty", node.name, "device/driver").resolve(strict=True)
        if not stat.S_ISCHR(info.st_mode) or driver.name != "cdc_acm":
            raise OSError(f"{alias} is not a CDC ACM device")
        return str(node), info.st_rdev, info.st_ino

    def __init__(self, device):
        alias = Path(device)
        target = self._target(alias)
        self._open(target[0])
        try:
            opened = os.fstat(self.serial.fileno())
            if ((opened.st_rdev, opened.st_ino) != target[1:]
                    or self._target(alias) != target):
                raise OSError(f"USB device changed during open: {device}")
        except BaseException:
            self.close()
            raise

    def resync(self):
        # A delimiter could complete an old 49-byte fragment. Never write again.
        try:
            self.serial.reset_output_buffer()
        except OSError:
            pass
        finally:
            self.close()


class TxFault(OSError):
    """Terminal failure in the transmit path."""


@dataclass
class Transmitter:
    sink: object
    mode: str
    clock: object = clock_ns
    success: int = 0
    skip: int = 0
    errors: int = 0
    partial: int = 0
    would_block: int = 0
    stalled: int = 0
    last_ns: int | None = None
    write_started_ns: int | None = None
    gap_min_ns: int | None = None
    gap_max_ns: int = 0
    gap_total_ns: int = 0

    def send(self, prepare):
        if self.errors and isinstance(self.sink, UsbSink):
            raise TxFault("USB TX fault latched; restart with fresh input")
        try:
            if self.sink.pending():
                self.stalled += 1
                raise TxFault("previous UART bytes are still pending")
            prepared_at = self.clock()
            data = encode(prepare(prepared_at))
            self.write_started_ns = self.clock()
            if (self.last_ns is not None and
                    prepared_at < self.last_ns + WATCHDOG_NS <= self.write_started_ns):
                # The process may have been descheduled while building the frame.
                data = encode(prepare(self.write_started_ns))
                self.write_started_ns = self.clock()
            written = self.sink.write(data)
            if written == 0:
                raise BlockingIOError("UART accepted no bytes")
            if written != len(data):
                self.partial += 1
                raise TxFault(f"partial UART write ({written}/{len(data)})")
        except OSError as error:
            self.errors += 1
            if isinstance(error, BlockingIOError):
                self.would_block += 1
            self.sink.resync()
            if isinstance(self.sink, UsbSink):
                raise TxFault(f"USB TX failed: {error}") from error
            raise TxFault(str(error)) from error
        sent = self.clock()
        if self.last_ns is not None:
            gap = sent - self.last_ns
            self.gap_total_ns += gap
            self.gap_max_ns = max(gap, self.gap_max_ns)
            self.gap_min_ns = gap if self.gap_min_ns is None else min(self.gap_min_ns, gap)
        self.last_ns = sent
        self.success += 1

    def snapshot(self, frame):
        intervals = max(0, self.success - 1)
        return {
            **({"pi_writes": self.success, "mega_accepted": None}
               if isinstance(self.sink, UsbSink) else {}),
            "mode": self.mode, "output": ("UART TX FAULT" if self.errors else
                                         "UART TX ACTIVE" if self.success else "UART TX WAIT"),
            "ok": self.success, "skip": self.skip, "errors": self.errors,
            "partial": self.partial, "would_block": self.would_block, "stall": self.stalled,
            "last_tx_monotonic_ms": None if self.last_ns is None else self.last_ns / 1e6,
            "interval_min_ms": None if not intervals else self.gap_min_ns / 1e6,
            "interval_mean_ms": None if not intervals else self.gap_total_ns / intervals / 1e6,
            "interval_max_ms": None if not intervals else self.gap_max_ns / 1e6,
            "udp_age_ms": frame.udp_age_ms, "connected": frame.connected,
            "controls_valid": frame.controls_valid, "user_valid": frame.user_valid,
        }

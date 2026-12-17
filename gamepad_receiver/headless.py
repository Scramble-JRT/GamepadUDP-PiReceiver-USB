"""Dedicated XInput controls on a simulated receive-only bench."""
import os
import re
from dataclasses import replace

from .report import xinput_fields
from .uart_transport import BAUD, UsbSink
from .usb_session import Halt, Inputs, UsbSession

BACK = 1 << 4
START = 1 << 5


class PtySink(UsbSink):
    def __init__(self, fd):
        import serial

        if fd < 3:
            raise Halt("expected inherited PTY slave")
        path = os.ttyname(fd)
        if not re.fullmatch(r"/dev/pts/[0-9]+", path):
            raise Halt("not a PTY slave")
        self.serial = serial.Serial(path, BAUD, timeout=0, write_timeout=0, exclusive=True)
        if not os.path.sameopenfile(fd, self.serial.fileno()):
            self.close()
            raise Halt("PTY changed")


class BackStop(Halt):
    """Operator ended this session normally."""


class PadInputs(Inputs):
    def __init__(self, watermark):
        super().__init__(watermark)
        self.released = False
        self.started = False

    def accept(self, packet, now):
        super().accept(packet, now)
        if packet.protocol != "xinput":
            raise Halt("bench requires XInput")
        if packet.type == "status":
            return True
        buttons = self.controls.buttons
        if buttons & BACK:
            # Abort inside the drain. No write can occur between two reports.
            raise BackStop("BACK")
        self.controls = replace(self.controls, buttons=buttons & ~(START | BACK))
        pressed = bool(buttons & START)
        if self.released and pressed and not self.started:
            # Check raw axes too: conversion to 8 bits can hide small movements.
            self.started = (xinput_fields(packet.raw) == (0x10, 0, 0, 0, 0, 0, 0, 0)
                            and not packet.user_valid)
        self.released = not pressed
        return True

    def permitted(self):
        return self.started and super().permitted()


class PadSession(UsbSession):
    inputs = PadInputs

    def __init__(self, config, udp, transmitter, **kwargs):
        if config.interface != "lo" or not isinstance(transmitter.sink, PtySink):
            raise Halt("simulation only")
        super().__init__(config, udp, transmitter, control=None, **kwargs)

    def run(self, stop):
        try:
            super().run(stop)
        except BackStop:
            # UsbSession already invalidated inputs and published STOPPED.
            return

    def _ready(self):
        self._fence()
        self.deadline = self.clock() + 300_000_000_000

    def _guard(self):
        if not self.state.permitted():
            raise Halt("START required")
        super()._guard()
        if self.last_sent is None:
            fields = xinput_fields(self.state.raw)
            if fields[0] & ~0x10 or any(fields[1:]) or self.state.packet.user_valid:
                raise Halt("non-neutral first frame")

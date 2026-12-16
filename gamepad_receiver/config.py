"""Validated settings for the practice LAN or an explicit loopback profile."""

import ipaddress
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Config:
    bind_ip: str = "192.168.3.100"
    bind_port: int = 5000
    peer_ip: str = "192.168.3.50"
    peer_port: int = 5001
    interface: str = "eth0"
    ack: bool = True
    monitor_port: int = 8080
    uart_device: str = "/dev/ttyAMA0"
    uart_transport: str = "gpio"

    def __post_init__(self):
        local, peer = (ipaddress.IPv4Address(value) for value in (self.bind_ip, self.peer_ip))
        if any(type(value) is not str for value in (self.bind_ip, self.peer_ip)):
            raise ValueError("IP addresses must be strings")
        if not isinstance(self.interface, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", self.interface):
            raise ValueError("invalid interface name")
        if any(address.is_unspecified or address.is_multicast
               or int(address) == 0xFFFFFFFF for address in (local, peer)):
            raise ValueError("expected unicast addresses")
        if not (local.is_loopback == peer.is_loopback == (self.interface == "lo")):
            raise ValueError("loopback requires both addresses and interface lo")
        for port in (self.bind_port, self.peer_port, self.monitor_port):
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("invalid port")
        if local == peer and self.bind_port == self.peer_port:
            raise ValueError("UDP bind and peer endpoints must differ")
        if type(self.ack) is not bool:
            raise ValueError("ack must be a boolean")
        if self.uart_transport == "gpio":
            if type(self.uart_device) is not str or not re.fullmatch(r"/dev/ttyAMA[0-9]+", self.uart_device):
                raise ValueError("set an explicit /dev/ttyAMA device, without aliases")
        elif self.uart_transport == "usb":
            if not isinstance(self.uart_device, str) or not re.fullmatch(
                    r"/dev/serial/by-id/usb-[^/\s\x00]+", self.uart_device):
                raise ValueError("USB requires one explicit /dev/serial/by-id/usb-... device")
        else:
            raise ValueError("uart_transport must be gpio or usb")

    @classmethod
    def load(cls, path: Path) -> "Config":
        with path.open("rb") as source:
            return cls(**tomllib.load(source))

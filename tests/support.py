"""Synthetic inputs, loopback endpoints, and verified original C++ oracles."""

import atexit
import hashlib
import json
import socket
import struct
import subprocess
import tempfile
import zipfile
from functools import lru_cache
from pathlib import Path

from gamepad_receiver.config import Config
from gamepad_receiver.packet import UINT32_MAX

ROOT = Path(__file__).resolve().parents[1]
M5 = "02_M5CoreS3_Receiver_UART32_20261114.zip"
CIELO = "20261122.zip"
HASHES = {
    M5: "04a2424cd2b73a236bfdd41b9576100bd3e1c760a0c9b4bd438ed7634893dfc7",
    CIELO: "4e62658c9c7147ef4fcfc85019ed481d62eb769243516b97332be3ba84c10c0f",
}


def xinput(low=0, high=0, lt=0, rt=0, axes=(0, 0, 0, 0), prefix=b"", padding=6):
    return prefix + struct.pack("<BBBBBBhhhh", 0, 20, low, high, lt, rt, *axes) + bytes(padding)


def packet(*, seq=1, reports=1, raw=None, **changes):
    fields = dict(v=3, type="status" if raw is None else "input", seq=seq, ms=312,
                  connected=True, protocol="xinput", vid="045e", pid="028e",
                  addr=1, ep=0 if raw is None else 1, raw="" if raw is None else raw.hex(),
                  reports=reports, dropped=0, user_valid=False, user_age_ms=UINT32_MAX,
                  user_raw="00" * 32)
    fields.update(changes)
    return json.dumps(fields, separators=(",", ":")).encode()


def free_port(kind):
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def peer_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.5)
    return sock


def loop_config(peer_port, ack=True):
    return Config(bind_ip="127.0.0.1", bind_port=free_port(socket.SOCK_DGRAM),
                  peer_ip="127.0.0.1", peer_port=peer_port, interface="lo",
                  monitor_port=free_port(socket.SOCK_STREAM), ack=ack)


@lru_cache(maxsize=2)
def executable(mega):
    temporary = tempfile.TemporaryDirectory(prefix="gamepad-oracle-")
    atexit.register(temporary.cleanup)
    folder = Path(temporary.name)
    filename = CIELO if mega else M5
    archive = ROOT / filename
    if not archive.is_file():
        from unittest import SkipTest
        raise SkipTest(f"external reference archive missing: {filename}")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != HASHES[filename]:
        raise ValueError(f"unverified input: {archive}")
    headers = {"GamepadUartFrame.h"}
    if not mega:
        headers.update({"UartForwarder.h", "ReceiverState.h", "GamepadPacket.h",
                        "GamepadReport.h", "PeerAck.h"})
    with zipfile.ZipFile(archive) as source:
        for entry in source.namelist():
            name = Path(entry).name
            if name in headers:
                (folder / name).write_bytes(source.read(entry))
    output = folder / "oracle"
    definitions = ["-DMEGA_ORACLE"] if mega else []
    subprocess.run(["g++", "-std=c++20", "-Wall", "-Wextra", "-Werror", "-O2",
                    *definitions, "-I", str(folder), str(ROOT / "tests/oracle.cpp"),
                    "-o", str(output)], check=True)
    return output


def oracle(commands, mega=False):
    result = subprocess.run([executable(mega)], input="\n".join(commands) + "\n",
                            text=True, capture_output=True, check=True, timeout=10)
    return result.stdout.splitlines()

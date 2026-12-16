"""Validate rendered recovery with Chromium CDP and a loopback-only receiver."""

import argparse
import base64
import dataclasses
import json
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from websockets.sync.client import connect
from support import ROOT, free_port, loop_config, packet, peer_socket, xinput
from test_service import http_state, until

arguments = argparse.ArgumentParser(description=__doc__)
arguments.add_argument("--output", type=Path, required=True, help="temporary output directory")
folder = arguments.parse_args().output.resolve()
folder.mkdir(parents=True, exist_ok=True)
with peer_socket() as peer, (folder / "chromium.stderr").open("w") as chrome_log:
    config = loop_config(peer.getsockname()[1])
    destination = (config.bind_ip, config.bind_port)
    path = folder / "simulation.toml"
    path.write_text("\n".join(f"{key} = {json.dumps(value)}"
                             for key, value in dataclasses.asdict(config).items()))
    service = subprocess.Popen([sys.executable, "-m", "gamepad_receiver", "--config", str(path)],
                               cwd=ROOT, stdout=subprocess.DEVNULL)
    sender_stop = threading.Event()
    hold_sender = threading.Event()
    status_only = threading.Event()

    def sender():
        seq = reports = 0
        while not sender_stop.wait(0.039):
            if hold_sender.is_set():
                continue
            seq += 1
            if status_only.is_set():
                data = packet(seq=seq, reports=reports)
            else:
                reports += 1
                data = packet(seq=seq, reports=reports, raw=xinput(
                    low=1, high=0x10, lt=68, axes=(-5000, 18000, 2345, -7000)),
                    user_valid=True, user_age_ms=0, user_raw=bytes(range(32)).hex())
            peer.sendto(data, destination)

    send_thread = threading.Thread(target=sender, daemon=True)
    send_thread.start()
    debugger = free_port(socket.SOCK_STREAM)
    chrome = subprocess.Popen(["chromium", "--headless", "--disable-gpu", "--no-first-run",
                               "--disable-background-networking", "--disable-component-update",
                               "--disable-extensions", "--hide-scrollbars",
                               f"--user-data-dir={folder}/profile",
                               "--remote-debugging-address=127.0.0.1",
                               f"--remote-debugging-port={debugger}", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=chrome_log)
    console = []
    events = []
    try:
        def target():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{debugger}/json/list",
                                            timeout=0.3) as page:
                    return next((entry["webSocketDebuggerUrl"] for entry in json.load(page)
                                 if entry["type"] == "page"), None)
            except OSError:
                return None

        with connect(until(target, timeout=10), max_size=8 * 1024 * 1024) as ws:
            command_id = 0

            def command(method, **params):
                global command_id
                command_id += 1
                ws.send(json.dumps(dict(id=command_id, method=method, params=params)))
                while True:
                    message = json.loads(ws.recv(timeout=5))
                    if message.get("id") == command_id:
                        if "error" in message:
                            raise RuntimeError(message["error"])
                        return message["result"]
                    if message.get("method") == "Runtime.exceptionThrown":
                        console.append(message["params"]["exceptionDetails"])
                    if message.get("method") == "Log.entryAdded":
                        events.append(message["params"]["entry"])

            def evaluate(expression):
                reply = command("Runtime.evaluate", expression=expression, returnByValue=True)
                assert "exceptionDetails" not in reply, reply
                return reply["result"].get("value")

            def size(width, height, mobile):
                command("Emulation.setDeviceMetricsOverride", width=width, height=height,
                        deviceScaleFactor=1, mobile=mobile)

            def screenshot(name):
                image = command("Page.captureScreenshot", format="png", captureBeyondViewport=False)
                (folder / f"{name}.png").write_bytes(base64.b64decode(image["data"]))

            command("Page.enable")
            command("Runtime.enable")
            command("Log.enable")
            command("Page.addScriptToEvaluateOnNewDocument", source="""window.pollTimes = [];
              const get = window.fetch;
              window.fetch = (...args) => {
                  if (args[0] === "/state.json") pollTimes.push(performance.now());
                  return get(...args);
              };""")
            # SSH session launches only a headless process with a temporary profile.
            # No X11 or Wayland display environment is used.
            size(1672, 941, False)
            url = f"http://127.0.0.1:{config.monitor_port}/"
            command("Page.navigate", url=url)
            until(lambda: evaluate('document.getElementById("pad")?.textContent === "PAD LIVE"'),
                  timeout=10)
            details = evaluate('''({
              title: document.title, url: location.href,
              panels: [...document.querySelectorAll("h2")].map(n => n.textContent.trim()),
              buttons: document.querySelectorAll(".buttons .pressed").length,
              axes: document.querySelectorAll(".axis progress").length,
              rows: [document.querySelectorAll("#network dd").length,
                     document.querySelectorAll("#uart dd").length],
              user: document.getElementById("user-meta").textContent,
              desktopWidth: document.documentElement.scrollWidth
            })''')
            assert details["title"] == "GamepadUDP-PiReceiver", details
            assert details["url"] == url and details["buttons"] == 3 and details["axes"] == 6, details
            assert details["rows"] == [7, 10] and details["user"].startswith("VALID"), details
            assert details["desktopWidth"] <= 1672, details
            assert evaluate('document.getElementById("mode").textContent') == "SIMULATION"
            screenshot("desktop-live")
            size(390, 844, True)
            until(lambda: evaluate("innerWidth === 390"))
            details["mobileWidth"] = evaluate("document.documentElement.scrollWidth")
            assert details["mobileWidth"] <= 390, details
            screenshot("mobile-live")
            until(lambda: evaluate("pollTimes.length >= 20"))
            samples = evaluate("pollTimes")
            gaps = [b - a for a, b in zip(samples, samples[1:])]
            details["poll_count"] = len(samples)
            details["poll_interval_median_ms"] = round(statistics.median(gaps), 2)

            status_only.set()
            hold_sender.set()
            service.send_signal(signal.SIGSTOP)
            try:
                until(lambda: evaluate('!document.getElementById("offline").hidden '
                                       '&& !document.body.innerText.includes("PAD LIVE") '
                                       '&& !document.querySelector(".buttons .pressed")'))
                screenshot("mobile-offline")
            finally:
                service.send_signal(signal.SIGCONT)
            hold_sender.clear()
            until(lambda: evaluate(
                'document.getElementById("offline").hidden && '
                'document.getElementById("udp").textContent === "UDP OK" && '
                'document.getElementById("pad").textContent === "PAD WAIT INPUT" && '
                'document.getElementById("uart").innerText.includes("WAIT INPUT · UART GAP") && '
                '!document.querySelector(".buttons .pressed")'))
            snapshot = http_state(config.monitor_port)
            assert snapshot["counters"]["uart_gap"] >= 1 and not snapshot["uart"]["controls_valid"]
            details["uart_gap_count"] = snapshot["counters"]["uart_gap"]
            details["status_did_not_restore_controls"] = True
            size(1672, 941, False)
            screenshot("desktop-recovery")
            status_only.clear()
            until(lambda: evaluate('document.getElementById("offline").hidden '
                                   '&& document.getElementById("pad").textContent === "PAD LIVE"'))
            assert not console, console
            app_errors = [entry["text"] for entry in events if entry.get("level") == "error"
                          and entry.get("source") != "network"]
            assert not app_errors, app_errors
            details["app_js_errors"] = len(console)
            details["offline_cleared_live"] = True
            details["live_recovered"] = True
            details["loaded_and_rendered"] = True
            try:
                command("Browser.close")
            except OSError:
                pass
        chrome.wait(7)
        before = http_state(config.monitor_port)["uart"]["ok"]
        after = until(lambda: state["uart"]["ok"] if (state := http_state(config.monitor_port))
                      ["uart"]["ok"] >= before + 5 else None)
        details["tx_after_browser_close"] = after - before
        (folder / "result.json").write_text(json.dumps(details, indent=2) + "\n")
        print(json.dumps(details, indent=2))
    finally:
        sender_stop.set()
        send_thread.join(timeout=1)
        for process in (chrome, service):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(3)

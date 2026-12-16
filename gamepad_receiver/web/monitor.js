"use strict";

const byId = id => document.getElementById(id);
const text = (id, value) => { byId(id).textContent = value; };
const dash = "—";
const age = value => value == null ? dash : `${value} ms`;
const interval = value => value == null ? dash : `${value.toFixed(2)} ms`;
const xid = "Up Down Left Right Back Start X A B Y Guide Touch LB RB LT RT LS RS".split(" ");
const hid = "Up Down Left Right Share Options Square Cross Circle Triangle PS Touch L1 R1 L2 R2 L3 R3".split(" ");
const buttonCells = xid.map(() => {
  const node = document.createElement("li");
  const name = document.createElement("b");
  const state = document.createElement("span");
  node.append(name, state);
  byId("buttons").append(node);
  return { node, name, state };
});

const axisCells = ["LX", "LY", "RX", "RY", "LT", "RT"].map(name => {
  const node = document.createElement("div");
  node.className = "axis";
  const label = document.createElement("b");
  label.textContent = name;
  const bar = document.createElement("progress");
  bar.max = 255;
  bar.setAttribute("aria-label", name);
  const value = document.createElement("span");
  node.append(label, bar, value);
  byId("axes").append(node);
  return { node, bar, value };
});

const networkNames = ["Bind", "Expected peer", "ACK", "Link", "Seq / reports / dropped",
                      "Bad / wrong source / old", "Queue events / drops / kernel"];
const uartNames = ["Mode", "Output", "UDP age", "Connected / controls / USER",
                   "TX OK / skip / error", "Partial / EAGAIN / stall",
                   "Min / mean / max", "Last TX (monotonic)",
                   "UART gaps ≥ 100 ms", "Recovery"];

function rows(id, names) {
  return names.map(name => {
    const label = document.createElement("dt");
    label.textContent = name;
    const value = document.createElement("dd");
    byId(id).append(label, value);
    return value;
  });
}

const networkRows = rows("network", networkNames);
const uartRows = rows("uart", uartNames);

function values(cells, entries) {
  cells.forEach((cell, i) => { cell.textContent = entries[i] ?? dash; });
}

function badge(id, value, good) {
  text(id, value);
  byId(id).classList.toggle("good", good);
}

function controls(mask, axes, protocol) {
  const labels = protocol === "hid" ? hid : xid;
  buttonCells.forEach(({ node, name, state }, i) => {
    const available = mask != null && !(protocol === "xinput" && i === 11);
    const pressed = available && Boolean(mask & (1 << i));
    name.textContent = labels[i];
    state.textContent = available ? (pressed ? "ON" : "OFF") : dash;
    node.classList.toggle("pressed", pressed);
  });
  axisCells.forEach(({ node, bar, value }, i) => {
    node.classList.toggle("invalid", !axes);
    bar.value = axes?.[i] ?? 0;
    value.textContent = axes?.[i] ?? dash;
  });
}

function render(s) {
  const n = s.network;
  const u = s.uart;
  const c = s.counters;
  const count = name => c[name] ?? 0;
  badge("lan", `LAN ${s.lan}`, s.lan === "UP");
  badge("udp", `UDP ${s.udp}`, s.udp === "OK");
  badge("pad", `PAD ${s.pad}`, u.controls_valid);
  badge("mode", u.mode, u.mode === "SIMULATION");
  text("summary", `IP ${n.bind.split(":")[0]} · VID ${s.vid} · PID ${s.pid} · EP ${s.ep || dash}` +
       ` · UDP ${age(s.udp_age_ms)} · IN ${age(s.input_age_ms)} · DEC ${age(s.decode_age_ms)}`);
  text("protocol", { xinput: "XInput", hid: "HID · PS4 profile" }[s.protocol] ?? "");
  controls(s.buttons, s.axes, s.protocol);
  text("counters", `RX ${count("rx")} · IN ${count("input")} · BAD ${count("bad")}` +
       ` · SRC ${count("src")} · DEC ${count("dec")} · REJ ${count("rej")}`);
  text("raw-meta", `${s.raw_current ? "VALID" : s.raw ? "LAST · INVALID" : "WAIT"}` +
       ` · EP ${s.raw_ep || dash} · ${age(s.input_age_ms)}`);
  text("raw", s.raw || dash);
  text("user-meta", `${s.user_status} · ${age(s.user_age_ms)}`);
  text("user", s.user_age_ms == null ? dash : s.user);
  values(networkRows, [n.bind, n.expected,
    `${n.ack_enabled ? "ON" : "OFF"} · ${count("ack_sent")} sent · ${count("ack_error")} errors`,
    `${n.interface} · ${s.lan}`,
    `${s.seq ?? dash} / ${s.reports ?? dash} / ${s.dropped ?? dash}`,
    `${count("bad")} / ${count("src")} / ${count("old")}`,
    `${count("queue_events")} / ${count("queue_drop")} / ${count("kernel_drop")}`]);
  const flag = valid => valid ? "YES" : "NO";
  values(uartRows, [u.mode, u.output, age(u.udp_age_ms),
    [u.connected, u.controls_valid, u.user_valid].map(flag).join(" / "),
    `${u.ok} / ${u.skip} / ${u.errors}`, `${u.partial} / ${u.would_block} / ${u.stall}`,
    [u.interval_min_ms, u.interval_mean_ms, u.interval_max_ms].map(interval).join(" / "),
    interval(u.last_tx_monotonic_ms), count("uart_gap"),
    s.recovery.state === "READY" ? "READY" : `${s.recovery.state} · ${s.recovery.reason}`]);
  byId("offline").hidden = true;
}

function offline() {
  byId("offline").hidden = false;
  [["lan", "LAN"], ["udp", "UDP"], ["pad", "PAD"], ["mode", ""]].forEach(
    ([id, label]) => badge(id, `${label} ${dash}`, false));
  ["summary", "counters", "raw-meta", "raw", "user-meta", "user"].forEach(id => text(id, dash));
  text("protocol", "");
  controls(null, null);
  values(networkRows, []);
  values(uartRows, []);
}

let lastSample = null;
let lastProgress = -Infinity;
let busy = false;

async function poll() {
  if (performance.now() - lastProgress >= 200) offline();
  if (busy) return;
  busy = true;
  try {
    const response = await fetch("/state.json", {
      cache: "no-store", signal: AbortSignal.timeout(150)
    });
    if (!response.ok) throw new Error("Monitor unavailable");
    const state = await response.json();
    if (state.sample_monotonic_ms !== lastSample) {
      lastSample = state.sample_monotonic_ms;
      lastProgress = performance.now();
      render(state);
    }
  } catch {
    offline();
  } finally {
    busy = false;
  }
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && performance.now() - lastProgress >= 200) offline();
});
poll();
setInterval(poll, 50);

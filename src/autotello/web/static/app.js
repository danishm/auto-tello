const $ = (id) => document.getElementById(id);
const address = (path) => `ws://${location.host}${path}`;
const MODES = { ground: "On the ground", taking_off: "Taking off", flying: "Flying", landing: "Landing" };
const LINKS = { switch: "main Wi-Fi switched over, no internet", dedicated: "Wi-Fi dongle", simulator: "simulator" };

let socket;
let status = { status: "offline" };

// ---- connection to the program ------------------------------------------

function open() {
  socket = new WebSocket(address("/ws"));
  socket.onmessage = (message) => {
    const data = JSON.parse(message.data);
    if (data.type === "status") show(data);
    else if (data.type === "event") addEvent(data.event);
    else if (data.type === "history") {
      $("log").replaceChildren();
      rows.clear();
      data.events.forEach(addEvent);
    }
  };
  socket.onclose = () => {
    show({ status: "offline" });
    setTimeout(open, 1000);
  };
}

function send(message) {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
}

// ---- telemetry -----------------------------------------------------------

const set = (id, text) => { if ($(id).textContent !== String(text)) $(id).textContent = text; };

function show(next) {
  status = next;
  const { state, mode } = next;
  const connected = next.status === "connected";
  const names = { offline: "AutoTello is not running", disconnected: "Not connected", connecting: "Connecting…", disconnecting: "Disconnecting…" };
  set("link", connected ? `${next.network} (${LINKS[next.link] ?? next.link})` : names[next.status]);
  set("connect", connected || next.status === "disconnecting" ? "Disconnect" : "Connect");
  $("connect").disabled = !(next.status === "disconnected" || (connected && mode === "ground"));
  $("takeoff").disabled = !(connected && mode === "ground" && next.fresh);
  $("land").disabled = !connected;
  $("emergency").disabled = !connected;
  $("photo").disabled = !(connected && next.video_live);
  showPad(next.pad);
  if (!connected) disarm();
  set("mode", MODES[mode] ?? "");
  const live = connected && next.video_live;
  $("novideo").hidden = live;
  set("novideo", connected ? "Waiting for video" : names[next.status]);
  $("video").style.opacity = live ? 1 : connected ? 0.3 : 0;

  showGuard(connected ? next.guard : null, live);

  const lost = connected && !next.fresh;
  document.querySelector(".tiles").classList.toggle("stale", !connected || lost);
  $("alert").hidden = !lost;
  set("alert", lost ? "No telemetry from the drone. The numbers shown are old." : "");

  set("battery", state?.battery ?? "–");
  const level = !state ? "" : state.battery <= 10 ? "critical" : state.battery < 20 ? "warning" : "";
  $("batterybar").style.width = `${state?.battery ?? 0}%`;
  $("batterybar").parentElement.className = `meter ${level}`;
  set("batterynote", level === "critical" ? "⚠ Landing now" : level === "warning" ? "⚠ Too low to take off" : "");
  set("speed", state ? state.speed.toFixed(1) : "–");
  set("yaw", state?.yaw ?? "–");
  $("needle").setAttribute("transform", `rotate(${state?.yaw ?? 0})`);
  set("tilt", state ? `${state.pitch}° / ${state.roll}°` : "–");
  $("horizon").setAttribute("transform", state ? `rotate(${-state.roll}) translate(0 ${Math.max(-14, Math.min(14, state.pitch / 2))})` : "");
  set("temperature", state?.temperature ?? "–");
  set("temperaturenote", state?.temperature >= 90 ? "⚠ Hot" : "");
  set("signal", next.signal ?? "–");
  const s = Math.floor(next.flight_seconds ?? 0);
  set("time", connected ? `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}` : "–");
  if (state && next.fresh) heights.push([performance.now(), state.height]);
  if (!connected) heights.length = 0;
  drawHeight();
}

let depthView = false;
function showGuard(guard, live) {
  $("guard").disabled = $("depth").disabled = !guard;
  $("guard").setAttribute("aria-checked", Boolean(guard?.on));
  $("depth").setAttribute("aria-checked", Boolean(guard) && depthView);
  const text = { slow: "slowing: ", stop: "stopped: ", blind: "stopped: " }[guard?.action] ?? "";
  const seen = guard?.ahead == null ? "can't tell what is ahead" : guard.ahead > 5.9 ? "nothing within 6 m" : `${guard.ahead.toFixed(1)} m ahead`;
  set("ahead", guard && live ? (guard.on ? `${text}${seen}` : `⚠ guard off, ${seen}`) : "");
  $("ahead").className = `ahead ${guard?.on ? guard.action : ""}`;
}

function showPad(pad) {
  $("pad").hidden = !pad;
  $("keys").hidden = Boolean(pad); // the keys still work; there is just no room to list both
  if (!pad) return;
  set("padname", pad.name);
  const place = (id, [x, y]) => {
    $(id).setAttribute("cx", x * 13);
    $(id).setAttribute("cy", -y * 13);
  };
  place("padleft", pad.left);
  place("padright", pad.right);
  if ($("padbuttons").childElementCount !== pad.buttons.length * 2) {
    $("padbuttons").replaceChildren(...pad.buttons.flatMap(([label, does]) => {
      const dt = document.createElement("dt");
      const dd = document.createElement("dd");
      dt.textContent = label;
      dd.textContent = does;
      return [dt, dd];
    }));
  }
  $("padbuttons").querySelectorAll("dt").forEach((dt, i) => dt.classList.toggle("down", pad.buttons[i][2]));
}

const heights = [];
let hover = null; // 0..1 across the chart

function drawHeight() {
  const now = performance.now();
  while (heights.length && now - heights[0][0] > 60_000) heights.shift();
  const top = Math.max(100, ...heights.map((h) => h[1]));
  const x = (t) => 300 - ((now - t) / 60_000) * 300;
  const y = (h) => 46 - (Math.max(0, h) / top) * 44;
  $("sparkline").setAttribute("d", heights.map(([t, h], i) => `${i ? "L" : "M"}${x(t).toFixed(1)} ${y(h).toFixed(1)}`).join(""));
  let picked = heights.at(-1);
  if (hover !== null && heights.length) {
    const t = now - (1 - hover) * 60_000;
    picked = heights.reduce((a, b) => (Math.abs(b[0] - t) < Math.abs(a[0] - t) ? b : a));
    $("sparkcursor").setAttribute("x1", x(picked[0]));
    $("sparkcursor").setAttribute("x2", x(picked[0]));
  }
  $("sparkcursor").toggleAttribute("hidden", hover === null || !heights.length);
  set("height", picked?.[1] ?? "–");
  set("heightat", hover !== null && picked ? `${Math.round((now - picked[0]) / 1000)} s ago` : "");
}
$("spark").onpointermove = (e) => {
  const box = $("spark").getBoundingClientRect();
  hover = Math.max(0, Math.min(1, (e.clientX - box.left) / box.width));
  drawHeight();
};
$("spark").onpointerleave = () => { hover = null; drawHeight(); };

// ---- actions -------------------------------------------------------------

let armed = null;
function disarm() {
  clearTimeout(armed);
  armed = null;
  $("emergency").classList.remove("armed");
  set("emergency", "Cut motors");
}
$("emergency").onclick = () => {
  if (armed) {
    send({ do: "emergency" });
    disarm();
  } else {
    $("emergency").classList.add("armed");
    set("emergency", "Press again: the drone will drop");
    armed = setTimeout(disarm, 3000);
  }
};
$("connect").onclick = () => send({ do: status.status === "connected" ? "disconnect" : "connect" });
$("takeoff").onclick = () => send({ do: "takeoff" });
$("land").onclick = () => send({ do: "land" });
$("photo").onclick = () => send({ do: "photo" });
$("guard").onclick = () => send({ do: "guard" });
$("depth").onclick = () => { depthView = !depthView; };
// Give the keyboard back to flying after a mouse click on a button.
document.addEventListener("pointerup", () => setTimeout(() => document.activeElement?.blur()));

const held = new Set();
const FLIGHT_KEYS = new Set([...document.querySelectorAll("[data-key]")].map((k) => k.dataset.key));
const axis = (plus, minus) => held.has(plus) - held.has(minus);
let moving = false;

function sendSticks() {
  const sticks = {
    side: axis("KeyD", "KeyA"),
    ahead: axis("KeyW", "KeyS"),
    up: axis("ArrowUp", "ArrowDown"),
    turn: axis("ArrowRight", "ArrowLeft"),
  };
  const now = Object.values(sticks).some(Boolean);
  if (now || moving) send({ do: "sticks", ...sticks, boost: held.has("ShiftLeft") });
  moving = now;
}
function key(event, down) {
  const code = event.code === "ShiftRight" ? "ShiftLeft" : event.code;
  if (event.ctrlKey || event.altKey || event.metaKey) return;
  if (down && code === "KeyL" && !event.repeat) send({ do: "land" });
  if (down && code === "KeyG" && !event.repeat && status.guard) send({ do: "guard" });
  if (down && code === "KeyP" && !event.repeat && status.video_live) send({ do: "photo" });
  if (!FLIGHT_KEYS.has(code)) return;
  if (status.mode && status.mode !== "ground") event.preventDefault();
  if (down) held.add(code); else held.delete(code);
  document.querySelector(`[data-key="${code}"]`).classList.toggle("down", down);
  if (!event.repeat) sendSticks();
}
addEventListener("keydown", (e) => key(e, true));
addEventListener("keyup", (e) => key(e, false));
function releaseAll() {
  held.clear();
  document.querySelectorAll("kbd.down").forEach((k) => k.classList.remove("down"));
  sendSticks();
}
addEventListener("blur", releaseAll);
document.addEventListener("visibilitychange", releaseAll);
setInterval(sendSticks, 100); // the program ignores input older than 0.4 s

// ---- action log ----------------------------------------------------------

const rows = new Map();
const FROM = { you: "You", controller: "Controller", safety: "Safety", system: "Program" };

function row(event, from, action, result = "", tone = "") {
  const tr = document.createElement("tr");
  const time = new Date(event.t * 1000).toLocaleTimeString([], { hour12: false });
  for (const text of [time, from, action, result, ""]) tr.insertCell().textContent = text;
  tr.cells[4].className = "num";
  if (tone) tr.cells[3].className = tone;
  $("log").prepend(tr);
  while ($("log").rows.length > 300) $("log").lastElementChild.remove();
  $("nolog").hidden = true;
  return tr;
}
function addEvent(event) {
  const { kind } = event;
  const from = FROM[event.source] ?? event.source;
  if (kind === "command") rows.set(`c${event.id}`, row(event, from, event.command, "waiting"));
  else if (kind === "sticks_start") rows.set(`s${event.id}`, row(event, from, event.text, "moving"));
  else if (kind === "reply" || kind === "sticks_end") {
    const id = (kind === "reply" ? "c" : "s") + event.id;
    const tr = rows.get(id);
    if (!tr) return;
    rows.delete(id);
    if (kind === "reply") {
      tr.cells[3].textContent = event.reply;
      tr.cells[3].className = event.ok === null ? "" : event.ok ? "good" : "bad";
      tr.cells[4].textContent = event.ms < 1000 ? `${event.ms} ms` : `${(event.ms / 1000).toFixed(1)} s`;
    } else {
      tr.cells[3].textContent = "stopped";
      tr.cells[4].textContent = `${event.seconds.toFixed(1)} s`;
    }
  } else if (kind === "mode") row(event, "Drone", MODES[event.mode]);
  else if (kind === "guard") row(event, "Guard", event.text, "", "");
  else if (kind === "guard_switch") row(event, from, event.text);
  else if (kind === "photo") row(event, from, "photo", event.text, "good");
  else if (kind === "note") row(event, "Program", event.text);
  else if (kind === "refused") row(event, "Safety", "Not done", event.text, "warn");
  else if (kind === "warning") row(event, "Program", "Warning", event.text, "warn");
  else if (kind === "unexpected") row(event, "Drone", "Unprompted message", event.text);
}

// ---- video ---------------------------------------------------------------

const context = $("video").getContext("2d");
const shown = [];

function openVideo() {
  const video = new WebSocket(address("/video"));
  video.binaryType = "blob";
  const next = () => video.readyState === WebSocket.OPEN && video.send(depthView ? "depth" : "next");
  video.onopen = next;
  video.onmessage = async ({ data }) => {
    if (data.size) {
      try {
        const picture = await createImageBitmap(data);
        if (picture.width !== $("video").width) {
          $("video").width = picture.width;
          $("video").height = picture.height;
        }
        context.drawImage(picture, 0, 0);
        picture.close();
        shown.push(performance.now());
      } catch { /* a damaged frame; the next one replaces it */ }
    }
    next();
  };
  video.onclose = () => setTimeout(openVideo, 1000);
}
setInterval(() => {
  const now = performance.now();
  while (shown.length && now - shown[0] > 1000) shown.shift();
  set("fps", status.video_live ? `${shown.length} fps` : "");
}, 500);

// /?clock replaces the action list with a running clock. Point the drone at the screen and take
// a screenshot: the difference between the two clocks in it is the video delay.
if (location.search === "?clock") {
  const clock = document.createElement("p");
  clock.className = "clock";
  document.querySelector(".timeline").replaceChildren(clock, $("log"), $("nolog"));
  $("log").hidden = $("nolog").hidden = true;
  const run = () => {
    clock.textContent = ((performance.now() / 1000) % 100).toFixed(2).padStart(5, "0");
    requestAnimationFrame(run);
  };
  run();
}

open();
openVideo();

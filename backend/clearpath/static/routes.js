// The walking-route page: choose a clear picture, mark the route on it, save,
// and see what ClearPath has found on it since.
// Corners are kept as shares of the picture's width and height (0 to 1).
"use strict";

const TOP_BAND = 0.12; // Ring's watermark; the server uses the same limit
const MAX_CORNERS = 20;
const PAGE_SIZE = 12;
const START_SHAPE = [[0.38, 0.45], [0.62, 0.45], [0.78, 0.92], [0.22, 0.92]];

const $ = (id) => document.getElementById(id);
const sections = ["loading", "pick", "draw", "clear", "saved"];

let cameras = [];
let drawing = null; // { camera, takenMs, points, selected }

// ── Helpers ──────────────────────────────────────────────────────────────

function show(name) {
  for (const id of sections) $(id).hidden = id !== name;
  say("");
  window.scrollTo(0, 0);
  $(name).querySelector("h1")?.focus();
}

function say(text, good = false) {
  const el = $("message");
  el.textContent = text;
  el.hidden = !text;
  el.classList.toggle("good", good);
  if (text) el.scrollIntoView({ block: "nearest" });
}

async function api(path, options) {
  let res;
  try {
    res = await fetch(path, options);
  } catch {
    throw new Error("ClearPath can't be reached. Check your internet connection and try again.");
  }
  if (res.status === 401) {
    location.reload(); // shows how to sign in
    return new Promise(() => {});
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(typeof body.detail === "string" ? body.detail : "Something went wrong. Please try again.");
  }
  return body;
}

const imageUrl = (kind, camera, takenMs) => `/api/${kind}?${new URLSearchParams({ camera, taken_ms: takenMs })}`;

const when = (ms) =>
  new Date(ms).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

const cameraName = (index) => (cameras.length > 1 ? `Camera ${index + 1}` : "Your camera");

function element(tag, props = {}, ...children) {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children);
  return el;
}

function button(text, onclick, className = "") {
  return element("button", { type: "button", className, onclick }, text);
}

const svgPoints = (points) => points.map(([x, y]) => `${x * 100},${y * 100}`).join(" ");

// ── Step 1: choose a picture ─────────────────────────────────────────────

async function load() {
  const data = await api("/api/cameras");
  cameras = data.cameras;
  $("account").textContent = data.account;
}

/** `choose` is what happens with the chosen picture. By default, a new route is marked on it. */
function showPick(only = null, choose = (camera, takenMs) => startDrawing(camera, takenMs, null)) {
  const list = $("cameras");
  list.replaceChildren();
  cameras.forEach((camera, index) => {
    if (only && camera.id !== only) return;
    if (cameras.length > 1) list.append(element("h2", {}, cameraName(index)));
    if (!camera.pictures.length) {
      list.append(element("p", {}, "No recent pictures. Walk past the camera once, then check again in a few minutes."));
      return;
    }
    const grid = element("div", { className: "grid" });
    const more = button("Show older pictures", () => addPictures(), "secondary");
    let shown = 0;
    const addPictures = () => {
      for (const takenMs of camera.pictures.slice(shown, shown + PAGE_SIZE)) {
        const label = when(takenMs);
        const img = element("img", { alt: "", loading: "lazy", src: imageUrl("picture", camera.id, takenMs) });
        const tile = button("", () => choose(camera.id, takenMs), "picture");
        tile.append(img, element("span", {}, label));
        img.onerror = () => tile.remove(); // deleted since the list was loaded
        grid.append(tile);
      }
      shown += PAGE_SIZE;
      more.hidden = shown >= camera.pictures.length;
    };
    addPictures();
    list.append(grid, element("div", { className: "actions" }, more));
  });
  $("no-pictures").hidden = cameras.length > 0;
  $("cancel-pick").hidden = !cameras.some((c) => c.route);
  $("refresh").onclick = async () => {
    try {
      await load();
      showPick(only, choose);
    } catch (error) {
      say(error.message);
    }
  };
  show("pick");
}

// ── Step 2: mark the route ───────────────────────────────────────────────

function startDrawing(camera, takenMs, route) {
  drawing = {
    camera,
    takenMs,
    points: (route ? route.points : START_SHAPE).map((p) => [...p]),
    selected: null,
  };
  const img = $("draw-image");
  img.onerror = () => say("This picture is no longer available. Please choose another one.");
  img.src = imageUrl(route ? "reference" : "picture", camera, takenMs);
  $("approve").checked = false;
  $("save").disabled = true;
  renderHandles();
  show("draw");
}

function middle(index) {
  const [a, b] = [drawing.points[index], drawing.points[(index + 1) % drawing.points.length]];
  return [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
}

/** Rebuilds the corners. Needed only when one is added or removed. */
function renderHandles() {
  const { points } = drawing;
  const handles = $("handles");
  handles.replaceChildren();
  points.forEach((_, index) => {
    const corner = button("", null, "corner");
    corner.setAttribute("aria-label", `Corner ${index + 1} of ${points.length}`);
    corner.setAttribute("aria-describedby", "keys-hint");
    corner.onfocus = () => select(index);
    corner.onpointerdown = (event) => startDrag(event, corner, index);
    corner.onkeydown = (event) => nudge(event, index);
    handles.append(corner);
    if (points.length < MAX_CORNERS) {
      const plus = button("", () => addCorner(index), "plus");
      plus.setAttribute("aria-label", `Add a corner after corner ${index + 1}`);
      handles.append(plus);
    }
  });
  place();
}

/** Moves everything to match drawing.points. */
function place() {
  const { points, selected } = drawing;
  const put = (el, [x, y]) => {
    el.style.left = `${x * 100}%`;
    el.style.top = `${y * 100}%`;
  };
  $("handles").querySelectorAll(".corner").forEach((el, i) => {
    put(el, points[i]);
    el.classList.toggle("selected", i === selected);
  });
  $("handles").querySelectorAll(".plus").forEach((el, i) => put(el, middle(i)));
  $("shape").setAttribute("points", svgPoints(points));
  $("remove-corner").disabled = selected === null || points.length <= 3;
}

function select(index) {
  drawing.selected = index;
  place();
}

function moveCorner(index, x, y) {
  drawing.points[index] = [Math.min(1, Math.max(0, x)), Math.min(1, Math.max(TOP_BAND, y))];
  place();
}

function startDrag(event, corner, index) {
  if (event.button !== 0) return;
  const box = $("stage").getBoundingClientRect();
  const [x, y] = drawing.points[index];
  // Keep the distance between the finger and the corner, so it doesn't jump.
  const [dx, dy] = [x * box.width - event.clientX, y * box.height - event.clientY];
  corner.setPointerCapture(event.pointerId);
  select(index);
  corner.onpointermove = (e) => moveCorner(index, (e.clientX + dx) / box.width, (e.clientY + dy) / box.height);
  corner.onpointerup = corner.onpointercancel = () => {
    corner.onpointermove = null;
  };
}

function nudge(event, index) {
  const step = event.shiftKey ? 0.05 : 0.01;
  const move = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[event.key];
  if (!move) return;
  event.preventDefault(); // don't scroll the page
  const [x, y] = drawing.points[index];
  moveCorner(index, x + move[0], y + move[1]);
}

function focusCorner(index) {
  $("handles").querySelectorAll(".corner")[index].focus({ preventScroll: true });
}

function addCorner(after) {
  drawing.points.splice(after + 1, 0, middle(after));
  renderHandles();
  focusCorner(after + 1);
}

function removeCorner() {
  const { points, selected } = drawing;
  if (selected === null || points.length <= 3) return;
  points.splice(selected, 1);
  drawing.selected = null;
  renderHandles();
  focusCorner(Math.min(selected, points.length - 1));
}

async function save() {
  const { camera, takenMs, points } = drawing;
  const saveButton = $("save");
  saveButton.disabled = true;
  saveButton.textContent = "Saving…";
  say("");
  try {
    const route = await api("/api/route", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ camera, taken_ms: takenMs, points, approved: $("approve").checked }),
    });
    cameras.find((c) => c.id === camera).route = route;
    showSaved();
    say("Your walking route is saved.", true);
  } catch (error) {
    say(error.message);
  } finally {
    saveButton.textContent = "Save route";
    saveButton.disabled = !$("approve").checked;
  }
}

// ── Another clear picture of the same route ──────────────────────────────

function showClear(cameraId, takenMs) {
  const camera = cameras.find((c) => c.id === cameraId);
  const img = $("clear-image");
  img.onerror = () => say("This picture is no longer available. Please choose another one.");
  img.src = imageUrl("picture", cameraId, takenMs);
  $("clear-shape").setAttribute("points", svgPoints(camera.route.points));
  $("clear-approve").checked = false;
  $("clear-save").disabled = true;
  $("clear-save").onclick = async () => {
    $("clear-save").disabled = true;
    try {
      camera.route = await api("/api/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ camera: cameraId, taken_ms: takenMs, approved: $("clear-approve").checked }),
      });
      showSaved();
      say("Saved. ClearPath will compare new pictures with this one too.", true);
    } catch (error) {
      say(error.message);
      $("clear-save").disabled = !$("clear-approve").checked;
    }
  };
  show("clear");
}

// ── Step 3: the saved route ──────────────────────────────────────────────

const PROBLEMS = {
  moved: "The camera seems to have moved, so the route can't be checked. Put the camera back, or choose a new picture and mark the route again.",
  night: "The newest picture was taken in different light, such as night vision, so it couldn't be compared. Add a clear picture taken in that light.",
  dark: "The newest picture was too dark to check.",
};

/** What ClearPath has found on a camera's route. */
function statusOf(camera) {
  const { status } = camera.route;
  const text = (value) => element("p", {}, value);
  if (!status) {
    return [element("div", { className: "status" }, text("No new pictures checked yet. ClearPath checks the route when the camera sees motion."))];
  }
  const parts = [];
  if (status.problem) parts.push(element("div", { className: "status" }, text(PROBLEMS[status.problem])));
  for (const found of status.obstructions) {
    const [left, top, right, bottom] = found.box.map((share) => share * 100);
    const mark = element("div", { className: "box" });
    Object.assign(mark.style, { left: `${left}%`, top: `${top}%`, width: `${right - left}%`, height: `${bottom - top}%` });
    const img = element("img", {
      alt: "Newest picture of the possible obstruction, with a yellow box around it",
      src: imageUrl("picture", camera.id, found.seen_ms),
    });
    const picture = element("div", { className: "stage" }, img, mark);
    const clear = button("Nothing is in the way", () => showClear(camera.id, found.seen_ms), "secondary");
    img.onerror = () => [picture, clear].forEach((el) => el.remove()); // deleted after 7 days
    parts.push(
      element(
        "div",
        { className: "status found" },
        element("p", {}, element("strong", {}, "Possible obstruction")),
        text(`Something has been in this spot since ${when(found.first_ms)}. Last seen ${when(found.seen_ms)}.`),
      ),
      picture,
      element("div", { className: "actions" }, clear),
    );
  }
  if (!status.obstructions.length && status.checked_ms) {
    const watching = status.watching
      ? "Something new was seen on the route. If it's still there in later pictures, ClearPath will show it here."
      : "Nothing new seen on the route.";
    parts.push(element("div", { className: "status" }, text(watching), text(`Last checked ${when(status.checked_ms)}.`)));
  }
  return parts;
}

function showSaved() {
  const list = $("routes");
  list.replaceChildren();
  cameras.forEach((camera, index) => {
    if (cameras.length > 1) list.append(element("h2", {}, cameraName(index)));
    const { route } = camera;
    if (!route) {
      list.append(
        element("p", {}, "No route yet."),
        element("div", { className: "actions" }, button("Choose a picture", () => showPick(camera.id))),
      );
      return;
    }
    const stage = $("shape").ownerSVGElement.cloneNode(true);
    stage.querySelector("polygon").removeAttribute("id");
    stage.querySelector("polygon").setAttribute("points", svgPoints(route.points));
    const img = element("img", {
      alt: "Your approved picture with the walking route marked in blue",
      src: imageUrl("reference", camera.id, route.taken_ms),
    });
    const adjust = button("Adjust the route", () => startDrawing(camera.id, route.taken_ms, route));
    img.onerror = () => {
      adjust.disabled = true;
      say("The approved picture is missing. Please choose a new one and mark the route again.");
    };
    list.append(
      ...statusOf(camera),
      element("div", { className: "stage" }, img, stage),
      element("p", { className: "hint" }, `Your approved picture, taken ${when(route.taken_ms)}`),
      element(
        "div",
        { className: "actions" },
        adjust,
        button("Choose a different picture", () => showPick(camera.id), "secondary"),
        button("Add a clear picture in different light", () => showPick(camera.id, showClear), "secondary"),
      ),
    );
  });
  show("saved");
}

// ── Start ────────────────────────────────────────────────────────────────

$("band").style.height = `${TOP_BAND * 100}%`;
$("cancel-pick").onclick = showSaved;
$("remove-corner").onclick = removeCorner;
$("reset").onclick = () => {
  drawing.points = START_SHAPE.map((p) => [...p]);
  drawing.selected = null;
  renderHandles();
};
$("approve").onchange = () => ($("save").disabled = !$("approve").checked);
$("save").onclick = save;
$("clear-approve").onchange = () => ($("clear-save").disabled = !$("clear-approve").checked);
$("clear-cancel").onclick = showSaved;
$("check-again").onclick = async () => {
  try {
    await load();
    showSaved();
  } catch (error) {
    say(error.message);
  }
};
$("back").onclick = () => showPick(drawing.camera);

load()
  .then(() => (cameras.some((c) => c.route) ? showSaved() : showPick()))
  .catch((error) => {
    $("loading").hidden = true;
    say(error.message);
  });

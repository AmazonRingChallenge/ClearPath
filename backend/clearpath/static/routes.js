// The walking-route page: choose a clear picture, mark the route on it, save,
// and see what ClearPath has found on it since.
// Corners are kept as shares of the picture's width and height (0 to 1).
import { $, api, button, element, imageUrl, say, send, sentence, stage, svgPoints, tag, when } from "./app.js";
import { routeState } from "./route-state.js";

const TOP_BAND = 0.12; // Ring's watermark; the server uses the same limit
const MAX_CORNERS = 20;
const PAGE_SIZE = 12;
const START_SHAPE = [[0.38, 0.45], [0.62, 0.45], [0.78, 0.92], [0.22, 0.92]];

const sections = ["loading", "pick", "draw", "clear", "saved"];

let cameras = [];
let drawing = null; // { camera, takenMs, points, selected }

// ── Helpers ──────────────────────────────────────────────────────────────

function show(name) {
  for (const id of sections) $(id).hidden = id !== name;
  say("");
  window.scrollTo(0, 0);
  $(name).querySelector("h1")?.focus();
  document.dispatchEvent(new CustomEvent("clearpath:step", { detail: name })); // for setup.js
}

const cameraName = (index) => (cameras.length > 1 ? `Camera ${index + 1}` : "Your camera");

// ── Step 1: choose a picture ─────────────────────────────────────────────

async function load() {
  ({ cameras } = await api("/api/cameras"));
}

const PICK = {
  route: {
    title: "Choose a clear picture",
    text: "Pick one where you can see the floor of the walking route, with nothing in the way and nobody in it. ClearPath will compare new pictures with this one.",
    choose: (camera, takenMs) => startDrawing(camera, takenMs, null),
  },
  light: {
    title: "Choose a clear picture in different light",
    text: "Pick one with nothing on the route, taken when the floor looks different: a door open, a lamp on, or at night.",
    choose: (camera, takenMs) => showClear(camera, takenMs),
  },
};

function showPick(only = null, purpose = "route") {
  const { title, text, choose } = PICK[purpose];
  $("pick-title").textContent = title;
  $("pick-text").textContent = text;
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
        const label = sentence(when(takenMs));
        const img = element("img", { alt: "", loading: "lazy", className: "loading", src: imageUrl("picture", camera.id, takenMs) });
        const tile = button("", () => choose(camera.id, takenMs), "picture");
        tile.append(img, element("span", {}, label));
        img.onload = () => img.classList.remove("loading");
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
      showPick(only, purpose);
    } catch (error) {
      say(error.message);
    }
  };
  show("pick");
  if (!cameras.some((c) => c.pictures.length)) waitForPictures(() => showPick(only, purpose));
}

/** Looks for the first picture by itself, so nobody has to keep pressing the button. */
function waitForPictures(found) {
  setTimeout(async () => {
    if ($("pick").hidden || cameras.some((c) => c.pictures.length)) return;
    if (!document.hidden) await load().catch(() => {});
    if ($("pick").hidden) return;
    if (cameras.some((c) => c.pictures.length)) found();
    else waitForPictures(found);
  }, 10_000);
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
    const route = await send("PUT", "/api/route", { camera, taken_ms: takenMs, points, approved: $("approve").checked });
    cameras.find((c) => c.id === camera).route = route;
    showSaved();
    say("Your walking route is saved.", "");
  } catch (error) {
    say(error.message);
  } finally {
    saveButton.textContent = "Save route";
    saveButton.disabled = !$("approve").checked;
  }
}

// ── Another clear picture of the same route ──────────────────────────────
// Approving a blocked picture makes ClearPath blind to whatever is in it, so this asks what the
// resident sees, and the easy answer changes nothing.

function showClear(cameraId, takenMs, box = null) {
  const camera = cameras.find((c) => c.id === cameraId);
  $("clear-text").textContent = box
    ? "Look at the floor inside the yellow box. Furniture that has shifted onto the route counts too."
    : "Look at the floor inside the green shape. Furniture that has shifted onto the route counts too.";
  $("clear-picture").replaceChildren(
    stage({
      src: imageUrl("picture", cameraId, takenMs),
      alt: "Picture from your camera with the walking route marked in green",
      route: camera.route.points,
      box,
      onerror: () => {
        $("clear-question").hidden = $("clear-confirm").hidden = true;
        say("This picture is no longer available. Please choose another one.");
      },
    }),
  );
  $("clear-question").hidden = false;
  $("clear-confirm").hidden = true;
  $("clear-yes").onclick = () => {
    showSaved();
    say(
      box
        ? "Thanks. ClearPath will keep showing it until the route is clear again."
        : "Thanks. That picture won't be used. Choose one with nothing on the route.",
      "",
    );
  };
  $("clear-no").onclick = () => {
    $("clear-question").hidden = true;
    $("clear-confirm").hidden = false;
    $("clear-confirm").scrollIntoView({ block: "nearest" });
    $("clear-confirm").querySelector("h2").focus({ preventScroll: true });
  };
  $("clear-save").disabled = false;
  $("clear-save").onclick = async () => {
    $("clear-save").disabled = true;
    try {
      camera.route = await send("POST", "/api/clear", { camera: cameraId, taken_ms: takenMs, approved: true });
      showSaved();
      say("Saved as a clear picture. If that was a mistake, you can remove it under Clear pictures.", "");
    } catch (error) {
      say(error.message);
      $("clear-save").disabled = false;
    }
  };
  show("clear");
}

async function removeClear(camera, takenMs) {
  try {
    camera.route = await send("POST", "/api/clear/remove", { camera: camera.id, taken_ms: takenMs });
    showSaved();
    say("Removed. ClearPath will check the route afresh with the next picture.", "");
  } catch (error) {
    say(error.message);
  }
}

// ── Step 3: the saved route ──────────────────────────────────────────────

function foundCard(camera, found) {
  const picture = stage({
    src: imageUrl("picture", camera.id, found.seen_ms),
    alt: "Newest picture of the possible obstruction, with a yellow box around it",
    box: found.box,
    onerror: () => [picture, wrong].forEach((el) => el.remove()), // deleted after 7 days
  });
  const wrong = button("Is this a mistake?", () => showClear(camera.id, found.seen_ms, found.box), "link");
  return element(
    "div",
    { className: "card" },
    tag("Possible obstruction", "alert", "attention"),
    picture,
    element("p", {}, `Here since ${when(found.first_ms)}. Last seen ${when(found.seen_ms)}.`),
    element("p", { className: "note" }, "Moved it? There's nothing to press. This goes away when your camera next sees the route clear."),
    wrong,
  );
}

/** What ClearPath has found on a camera's route. */
function statusOf(camera) {
  const state = routeState(camera);
  const found = camera.route.status?.obstructions ?? [];
  if (found.length) {
    const problem = state.problem
      ? [element("p", { className: "note attention" }, element("strong", {}, `${state.problem.title}. `), state.problem.text)]
      : [];
    return [...problem, ...found.map((one) => foundCard(camera, one))];
  }
  const className = state.kind === "problem" ? "note attention" : "note";
  return [element("p", { className }, element("strong", {}, `${state.title}. `), state.text)];
}

function clearPictures(camera) {
  const { route } = camera;
  const list = element("div", { className: "grid" });
  for (const takenMs of route.also_clear) {
    const label = sentence(when(takenMs));
    const remove = button("Remove", () => removeClear(camera, takenMs), "secondary");
    remove.setAttribute("aria-label", `Remove the picture from ${label}`);
    list.append(
      element(
        "div",
        {},
        stage({ src: imageUrl("reference", camera.id, takenMs), alt: `Clear picture from ${label}`, route: route.points }),
        element("p", {}, label),
        remove,
      ),
    );
  }
  return element(
    "section",
    { className: "card" },
    element("h3", {}, "Clear pictures"),
    element(
      "p",
      {},
      "The floor can look different when a door opens, a lamp is on or it's night. Show ClearPath a clear picture in each light so it isn't fooled.",
    ),
    ...(route.also_clear.length
      ? [element("p", {}, "You added these. Remove any that show something on the route."), list]
      : []),
    element("div", { className: "actions" }, button("Add a clear picture", () => showPick(camera.id, "light"), "secondary")),
  );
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
    const adjust = button("Adjust the route", () => startDrawing(camera.id, route.taken_ms, route));
    list.append(
      ...statusOf(camera),
      element("div", { className: "actions" }, checkAgain()),
      element(
        "section",
        { className: "card" },
        element("h3", {}, "Where people walk"),
        stage({
          src: imageUrl("reference", camera.id, route.taken_ms),
          alt: "Your approved picture with the walking route marked in green",
          route: route.points,
          onerror: () => {
            adjust.disabled = true;
            say("The approved picture is missing. Please choose a new one and mark the route again.");
          },
        }),
        element("p", { className: "hint" }, `Your clear picture, taken ${when(route.taken_ms)}. If the camera moves, choose a new one.`),
        element("div", { className: "actions" }, adjust, button("Choose a new picture", () => showPick(camera.id), "secondary")),
      ),
      clearPictures(camera),
    );
  });
  show("saved");
}

function checkAgain() {
  return button(
    "Check for updates",
    async () => {
      try {
        await load();
        showSaved();
        say("This is the latest.", "");
      } catch (error) {
        say(error.message);
      }
    },
    "secondary",
  );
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
$("clear-cancel").onclick = showSaved;
$("back").onclick = () => showPick(drawing.camera);

load()
  .then(() => (cameras.some((c) => c.route) ? showSaved() : showPick()))
  .catch((error) => {
    $("loading").hidden = true;
    say(error.message);
  });

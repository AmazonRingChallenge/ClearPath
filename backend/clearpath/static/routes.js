// The walking-route page: choose a clear picture, mark a route on it, save,
// and see what ClearPath has found on it since. With one route the page opens on it.
// With more routes or cameras it opens on a list of them.
// Corners are kept as shares of the picture's width and height (0 to 1).
import { $, api, button, element, icon, imageUrl, say, send, sentence, setBack, stage, svgPoints, t, tag, when } from "./app.js";
import { wrong } from "./mistake.js";
import { cameraRow, condition, ringCameras } from "./ring-cameras.js";
import { GLARE_GONE, routeState } from "./route-state.js";
import { obstruction, thing } from "./tasks.js";

const TOP_BAND = 0.12; // Ring's watermark; the server uses the same limit
const MAX_CORNERS = 20;
const PAGE_SIZE = 12;
const START_SHAPE = [[0.38, 0.45], [0.62, 0.45], [0.78, 0.92], [0.22, 0.92]];

const sections = ["loading", "choose", "looking", "pick", "draw", "clear", "saved", "route"];

let cameras = [];
let drawing = null; // { camera, route (null for a new one), takenMs, start, points, selected }

// ── Helpers ──────────────────────────────────────────────────────────────

/** `goBack` is what Back at the top of the page does here, if it isn't leaving the page. */
function show(name, goBack = null) {
  setBack(goBack);
  for (const id of sections) $(id).hidden = id !== name;
  say("");
  window.scrollTo(0, 0);
  $(name).querySelector("h1")?.focus();
  document.dispatchEvent(new CustomEvent("clearpath:step", { detail: name })); // for setup.js
}

const allRoutes = () => cameras.flatMap((camera) => camera.routes.map((route) => ({ camera, route })));

/** The same camera and route after a reload, or undefined if they're gone. */
function find(cameraId, routeId) {
  const camera = cameras.find((c) => c.id === cameraId);
  const route = camera?.routes.find((r) => r.id === routeId);
  return route && { camera, route };
}

/** Does something on the server, then shows how things are now. */
async function change(work, then, done) {
  try {
    await work();
    await load();
    then();
    say(done, "");
  } catch (error) {
    say(error.message);
  }
}

const field = (label, input) => element("label", { className: "field" }, label, input);

/** Turns a name into a box to type in. `save` gets the new name. */
function renameForm(label, name, save, cancel) {
  const input = element("input", { type: "text", value: name, maxLength: 40, required: true });
  const form = element(
    "form",
    {},
    field(label, input),
    element("div", { className: "actions" }, element("button", {}, t("Save name")), button(t("Cancel"), cancel, "secondary")),
  );
  form.onsubmit = (event) => {
    event.preventDefault();
    save(input.value);
  };
  return form;
}

/** Asks before doing something that can't be undone. */
function confirmCard(title, text, yes, onYes, onNo) {
  const card = element(
    "section",
    { className: "card attention" },
    element("h2", { tabIndex: -1 }, title),
    element("p", {}, text),
    element("div", { className: "actions" }, button(yes, onYes, "danger"), button(t("Keep it"), onNo, "secondary")),
  );
  return card;
}

function swap(old, card) {
  old.replaceWith(card);
  card.scrollIntoView({ block: "nearest" });
  card.querySelector("h2, input").focus({ preventScroll: true });
}

// ── Step 1: choose a picture ─────────────────────────────────────────────

async function load() {
  ({ cameras } = await api("/api/cameras"));
}

const PICK = {
  route: {
    title: t("Choose a clear picture"),
    text: t("Pick one where you can see the floor of the walking route, with nothing in the way and nobody in it. ClearPath will compare new pictures with this one."),
    choose: (camera, route, takenMs) => (route ? drawAgain(camera, route, takenMs) : startDrawing(camera, route, takenMs, "picture")),
  },
  light: {
    title: t("Choose a clear picture in different light"),
    text: t("Pick one with nothing on the route, taken when the floor looks different: a door open, a lamp on, or at night."),
    choose: (camera, route, takenMs) => showClear(camera, route, takenMs),
  },
};

/** Nothing is saved from a camera until it's chosen here. */
async function showChoose() {
  const list = $("choices");
  const row = (camera) =>
    cameraRow(
      camera,
      button(t("Use this camera"), async (event) => {
        event.target.disabled = true;
        try {
          await send("POST", "/api/camera", { camera: camera.id, use: true });
          await load();
          showPick(camera.id);
        } catch (error) {
          say(error.message);
          event.target.disabled = false;
        }
      }, "secondary small"),
    );
  // Without Ring's answer there is only what ClearPath knows itself.
  const draw = (atRing = []) => {
    const known = cameras.filter((c) => !c.chosen).map((c) => {
      const there = atRing.find((r) => r.id === c.id);
      return there ? { ...there, name: c.named ? c.name : there.name } : { online: null, ...c };
    });
    list.replaceChildren(...[...known, ...atRing.filter((r) => !r.listed)].map(row));
  };
  draw();
  $("finding").hidden = false;
  $("none").hidden = true;
  show("choose", cameras.some((c) => c.chosen) ? showList : null);
  let problem = "";
  try {
    draw(await ringCameras());
  } catch (error) {
    problem = error.message;
  }
  if ($("choose").hidden) return;
  $("finding").hidden = true;
  $("none").hidden = list.childElementCount > 0 || Boolean(problem);
  if (problem) say(problem);
}

/** `only` limits it to one camera. `route` is the one the picture is for, or null for a new one. */
function showPick(only = null, route = null, purpose = "route") {
  if (!only && !cameras.some((c) => c.chosen)) {
    showChoose();
    return;
  }
  const { title, text, choose } = PICK[purpose];
  $("pick-title").textContent = title;
  $("pick-text").textContent = text;
  const list = $("cameras");
  list.replaceChildren();
  const choices = cameras.filter((c) => (only ? c.id === only : c.chosen));
  choices.forEach((camera) => {
    if (cameras.length > 1) list.append(element("h2", {}, camera.name));
    if (!camera.pictures.length) {
      list.append(element("p", {}, t("No recent pictures. Walk past the camera once, then check again in a few minutes.")));
      return;
    }
    const grid = element("div", { className: "grid" });
    const more = button(t("Show older pictures"), () => addPictures(), "secondary");
    let shown = 0;
    const addPictures = () => {
      for (const takenMs of camera.pictures.slice(shown, shown + PAGE_SIZE)) {
        const label = sentence(when(takenMs));
        const img = element("img", { alt: "", loading: "lazy", className: "loading", src: imageUrl("picture", camera.id, takenMs) });
        const tile = button("", () => choose(camera, route, takenMs), "picture");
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
  $("no-pictures").hidden = choices.length > 0;
  $("refresh").onclick = async () => {
    try {
      await load();
      showPick(only, route, purpose);
    } catch (error) {
      say(error.message);
    }
  };
  show("pick", allRoutes().length || cameras.length > 1 ? () => showSaved(only, route?.id) : null);
  if (!cameras.some((c) => c.pictures.length)) waitForPictures(() => showPick(only, route, purpose));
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

// ── After the camera moved: ClearPath finds the route in a new picture ───

/** Without `takenMs`, ClearPath also picks the picture. */
async function newView(camera, route, takenMs = null) {
  show("looking", () => showSaved(camera.id, route.id));
  const query = new URLSearchParams({ camera: camera.id, route: route.id, ...(takenMs ? { taken_ms: takenMs } : {}) });
  try {
    return await api(`/api/route/new-view?${query}`);
  } catch {
    return { taken_ms: takenMs, points: null }; // the resident can always mark it by hand
  }
}

const stillLooking = () => !$("looking").hidden;

async function updateRoute(camera, route) {
  const found = await newView(camera, route);
  if (!stillLooking()) return;
  if (found.points) {
    startDrawing(camera, route, found.taken_ms, "picture", found.points);
    return;
  }
  showPick(camera.id, route);
  say(t("ClearPath couldn't find your route from this angle by itself. Choose a clear picture and mark the route on it."), "");
}

/** The resident picked another picture for a route they have. */
async function drawAgain(camera, route, takenMs) {
  const found = await newView(camera, route, takenMs);
  if (stillLooking()) startDrawing(camera, route, takenMs, "picture", found.points);
}

// ── Step 2: mark the route ───────────────────────────────────────────────

/** `kind` is "reference" for a picture that is already approved. Its route keeps its shape then.
 * `found` is where ClearPath thinks the route is in this picture. */
function startDrawing(camera, route, takenMs, kind, found = null) {
  const start = found ?? (route && kind === "reference" ? route.points : START_SHAPE);
  drawing = { camera, route, takenMs, start: found ?? START_SHAPE, points: start.map((p) => [...p]), selected: null };
  $("draw-title").textContent = found ? t("Is the route in the right place?") : t("Mark the walking route");
  $("draw-help").hidden = Boolean(found);
  $("found-help").hidden = !found;
  const img = $("draw-image");
  img.onerror = () => say(t("This picture is no longer available. Please choose another one."));
  img.src = imageUrl(kind, camera.id, takenMs);
  // Other routes marked on the same picture, so it's easy to see what is covered already.
  const others = kind === "reference" ? camera.routes.filter((r) => r !== route && r.taken_ms === takenMs) : [];
  $("others").replaceChildren(
    ...others.map((other) => {
      const shape = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
      shape.setAttribute("points", svgPoints(other.points));
      return shape;
    }),
  );
  $("others-hint").hidden = !others.length;
  // The first route needs no name. It gets one when there is something to tell it from.
  const named = camera.routes.length > (route ? 1 : 0);
  $("route-name-field").hidden = !named;
  $("route-name").value = named && route ? route.name : "";
  $("approve").checked = false;
  $("approve-field").hidden = Boolean(found); // the button says it instead
  $("save").textContent = saveLabel();
  $("save").disabled = !canSave();
  renderHandles();
  // Back to where the picture came from: the list of pictures, or the route it's approved for.
  show("draw", kind === "reference" || found ? () => showSaved(camera.id, route?.id) : () => showPick(camera.id, route));
}

/** For a route ClearPath found, pressing the button is also how the resident says the floor is empty. */
const suggested = () => !$("found-help").hidden;
const saveLabel = () => (suggested() ? t("Looks right, and the floor is empty") : t("Save route"));
const canSave = () => suggested() || $("approve").checked;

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
    corner.setAttribute("aria-label", t("Corner {number} of {count}", { number: index + 1, count: points.length }));
    corner.setAttribute("aria-describedby", "keys-hint");
    corner.onfocus = () => select(index);
    corner.onpointerdown = (event) => startDrag(event, corner, index);
    corner.onkeydown = (event) => nudge(event, index);
    handles.append(corner);
    if (points.length < MAX_CORNERS) {
      const plus = button("", () => addCorner(index), "plus");
      plus.setAttribute("aria-label", t("Add a corner after corner {number}", { number: index + 1 }));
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
  const { camera, route, takenMs, points } = drawing;
  const saveButton = $("save");
  saveButton.disabled = true;
  saveButton.textContent = t("Saving…");
  say("");
  try {
    const name = $("route-name").value.trim();
    const saved = await send("PUT", "/api/route", {
      camera: camera.id,
      ...(route ? { route: route.id, version: route.version } : { route: "new" }),
      taken_ms: takenMs,
      points,
      approved: canSave(),
      ...(name ? { name } : {}),
    });
    const lost = route?.also_clear.length > 0 && route.taken_ms !== takenMs;
    const newCamera = !camera.routes.length && allRoutes().length > 0;
    await load();
    // One movement of the camera affects every route on it.
    const next = find(camera.id, saved.id)?.camera.routes.find((r) => r.status?.problem === "moved");
    if (suggested() && next) {
      await updateRoute(cameras.find((c) => c.id === camera.id), next);
      say(t("Saved. This is the next route on this camera: {name}.", next), "");
      return;
    }
    showSaved(camera.id, saved.id);
    say(`${t("Your walking route is saved.")}${lost ? ` ${t("Your extra clear pictures showed the old view, so they're gone. Add new ones for other light, such as night.")}` : ""}${newCamera ? ` ${t("People you invited can't see this camera until you share it with them, in Settings, Family.")}` : ""}`, "");
  } catch (error) {
    say(error.message);
  } finally {
    saveButton.textContent = saveLabel();
    saveButton.disabled = !canSave();
  }
}

// ── Another clear picture of the same route ──────────────────────────────
// Approving a blocked picture makes ClearPath blind to whatever is in it, so this asks what the
// resident sees, and the easy answer changes nothing.

function showClear(camera, route, takenMs) {
  const goBack = () => showSaved(camera.id, route.id);
  $("clear-picture").replaceChildren(
    stage({
      src: imageUrl("picture", camera.id, takenMs),
      alt: t("Picture from your camera with the walking route marked in green"),
      route: route.points,
      onerror: () => {
        $("clear-question").hidden = $("clear-confirm").hidden = true;
        say(t("This picture is no longer available. Please choose another one."));
      },
    }),
  );
  $("clear-question").hidden = false;
  $("clear-confirm").hidden = true;
  $("clear-cancel").onclick = goBack;
  $("clear-yes").onclick = () => {
    goBack();
    say(t("Thanks. That picture won't be used. Choose one with nothing on the route."), "");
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
      await send("POST", "/api/clear", { camera: camera.id, route: route.id, version: route.version, taken_ms: takenMs, approved: true });
      await load();
      goBack();
      say(t("Saved as a clear picture. If that was a mistake, you can remove it under Clear pictures."), "");
    } catch (error) {
      say(error.message);
      $("clear-save").disabled = false;
    }
  };
  show("clear", () => showPick(camera.id, route, "light"));
}

const removeClear = (camera, route, takenMs) =>
  change(
    () => send("POST", "/api/clear/remove", { camera: camera.id, route: route.id, version: route.version, taken_ms: takenMs }),
    () => showSaved(camera.id, route.id),
    t("Removed. ClearPath will check the route afresh with the next picture."),
  );

// ── Step 3: a saved route ──────────────────────────────────────────────

function foundCard(camera, route, found) {
  const picture = stage({
    src: imageUrl("picture", camera.id, found.seen_ms),
    alt: t("Newest picture of the possible obstruction, with a box around it"),
    box: found.box,
    label: thing(found),
    onerror: () => picture.remove(), // deleted after 7 days
  });
  const reload = async () => {
    await load();
    showSaved(camera.id, route.id);
  };
  return element(
    "div",
    { className: "card" },
    tag(obstruction(found), "alert", "attention"),
    picture,
    element("p", {}, t("Here since {since}. Last seen {seen}.", { since: when(found.first_ms), seen: when(found.seen_ms) })),
    element("p", { className: "note" }, t("Moved it? There's nothing to press. This goes away when your camera next sees the route clear.")),
    wrong(found, reload),
  );
}

/** What ClearPath has found on a route. */
function statusOf(camera, route) {
  const state = routeState({ route });
  const found = route.status?.obstructions ?? [];
  if (found.length) {
    const problem = state.problem
      ? [element("p", { className: "note attention" }, element("strong", {}, `${state.problem.title}. `), state.problem.text)]
      : [];
    return [...problem, ...found.map((one) => foundCard(camera, route, one))];
  }
  const className = state.kind === "problem" ? "note attention" : "note";
  return [element("p", { className }, element("strong", {}, `${state.title}. `), state.text)];
}

function clearPictures(camera, route) {
  const list = element("div", { className: "grid" });
  for (const takenMs of route.also_clear) {
    const label = sentence(when(takenMs));
    const remove = button(t("Remove"), () => removeClear(camera, route, takenMs), "secondary");
    remove.setAttribute("aria-label", t("Remove the picture from {when}", { when: when(takenMs) }));
    list.append(
      element(
        "div",
        {},
        stage({ src: imageUrl("reference", camera.id, takenMs), alt: t("Clear picture from {when}", { when: when(takenMs) }), route: route.points }),
        element("p", {}, label),
        remove,
      ),
    );
  }
  return element(
    "section",
    { className: "card" },
    element("h3", {}, t("Clear pictures")),
    element(
      "p",
      {},
      t("The floor can look different when a door opens, a lamp is on or it's night. Show ClearPath a clear picture in each light so it isn't fooled."),
    ),
    ...(route.status?.glare_gone ? [element("p", { className: "note attention" }, GLARE_GONE)] : []),
    ...(route.also_clear.length
      ? [element("p", {}, t("You added these. Remove any that show something on the route.")), list]
      : []),
    element("div", { className: "actions" }, button(t("Add a clear picture"), () => showPick(camera.id, route, "light"), "secondary")),
  );
}

/** One route, or the list if it isn't there (any more) and there is a choice. */
function showSaved(cameraId = null, routeId = null) {
  const routes = allRoutes();
  const only = routes.length === 1 && cameras.length === 1 ? routes[0] : null;
  const place = find(cameraId, routeId) ?? only;
  if (place) showRoute(place, Boolean(only));
  else showList();
}

function showRoute({ camera, route }, only) {
  const again = () => showSaved(camera.id, route.id);
  const moved = route.status?.problem === "moved";
  history.replaceState(null, "", only ? "/routes" : `#${new URLSearchParams({ camera: camera.id, route: route.id })}`);
  const adjust = button(t("Adjust the route"), () => startDrawing(camera, route, route.taken_ms, "reference"));
  const manage = element("section", { className: "card" });
  const rename = () =>
    swap(
      manage,
      element(
        "section",
        { className: "card" },
        renameForm(
          t("Name of this route"),
          route.name,
          (name) => change(() => send("POST", "/api/route/name", { camera: camera.id, route: route.id, version: route.version, name }), again, t("Saved.")),
          again,
        ),
      ),
    );
  const remove = () =>
    swap(
      manage,
      confirmCard(
        t("Remove the route {name}?", route),
        t("ClearPath stops watching it, and its clear pictures are deleted. What it noticed stays in History for a while."),
        t("Remove this route"),
        () => change(() => send("POST", "/api/route/remove", { camera: camera.id, route: route.id, version: route.version }), () => (allRoutes().length ? showSaved() : showPick()), t("The route is removed.")),
        again,
      ),
    );
  manage.append(
    element("h3", {}, only ? t("More routes") : t("This route")),
    ...(only ? [element("p", {}, t("ClearPath can watch several routes, such as bed to bathroom and the way to the front door."))] : []),
    element(
      "div",
      { className: "actions" },
      ...(only ? [button(t("Add another route"), () => addRoute(camera), "secondary"), button(t("Cameras and routes"), showList, "secondary")] : []),
      ...(only ? [] : [button(t("Rename"), rename, "secondary")]),
      button(t("Remove this route"), remove, "link"),
    ),
  );
  $("route-title").textContent = only ? route.name : route.where || route.name;
  $("one-route").replaceChildren(
    ...statusOf(camera, route),
    element("div", { className: "actions" }, ...(moved ? [button(t("Update the route"), () => updateRoute(camera, route))] : []), checkAgain(camera, route)),
    element(
      "section",
      { className: "card" },
      element("h3", {}, t("Where people walk")),
      stage({
        src: imageUrl("reference", camera.id, route.taken_ms),
        alt: t("Your approved picture with the walking route marked in green"),
        route: route.points,
        onerror: () => {
          adjust.disabled = true;
          say(t("The approved picture is missing. Please choose a new one and mark the route again."));
        },
      }),
      element("p", { className: "hint" }, t("Your clear picture, taken {when}. If the camera moves, choose a new one.", { when: when(route.taken_ms) })),
      element("div", { className: "actions" }, adjust, button(t("Choose a new picture"), () => showPick(camera.id, route), "secondary")),
    ),
    clearPictures(camera, route),
    manage,
  );
  show("route", only ? null : showList);
}

function checkAgain(camera, route) {
  return button(t("Check for updates"), () => change(async () => {}, () => showSaved(camera.id, route.id), t("This is the latest.")), "secondary");
}

// ── All cameras and routes ───────────────────────────────────────────────

/** A second route is usually in the same view, so start on the picture that's already approved. */
function addRoute(camera) {
  const [first] = camera.routes;
  if (first) startDrawing(camera, null, first.taken_ms, "reference");
  else showPick(camera.id);
}

function routeRow(camera, route) {
  const state = routeState({ route });
  const className = state.kind === "attention" || state.kind === "problem" ? "row warn" : "row";
  return element(
    "li",
    {},
    element(
      "button",
      { type: "button", className, onclick: () => showSaved(camera.id, route.id) },
      icon(state.kind === "clear" ? "check" : state.kind === "attention" || state.kind === "problem" ? "alert" : "route"),
      element("span", {}, element("strong", {}, route.name), state.title),
      icon("next"),
    ),
  );
}

function cameraPart(camera) {
  const head = element("h2", {}, camera.name);
  const part = element("section", { className: "camera" }, head, element("p", { className: "condition", hidden: true }));
  part.dataset.device = camera.id.split("/")[0];
  const update = (body, done) => change(() => send("POST", "/api/camera", { camera: camera.id, ...body }), showList, done);
  if (!camera.chosen) {
    part.append(
      element("p", {}, camera.off ? t("Not used. ClearPath keeps no pictures from this camera.") : t("Not chosen. ClearPath saves no new pictures from this camera.")),
      element("div", { className: "actions" }, button(t("Use this camera"), () => update({ use: true }, t("{name} is in use again. Its next picture appears after it sees motion.", camera)), "secondary")),
    );
    return part;
  }
  if (camera.routes.length) part.append(element("ul", { className: "rows" }, ...camera.routes.map((route) => routeRow(camera, route))));
  else part.append(element("p", {}, t("No route yet.")));

  const actions = element("div", { className: "actions" });
  if (camera.can_add_route) actions.append(button(camera.routes.length ? t("Add another route") : t("Add a route"), () => addRoute(camera), "secondary"));
  actions.append(
    button(t("Rename camera"), () => swap(actions, renameForm(t("Name of this camera"), camera.name, (name) => update({ name }, t("Saved.")), showList)), "link"),
    button(
      t("Stop using this camera"),
      () =>
        swap(
          actions,
          confirmCard(
            t("Stop using {name}?", camera),
            t("ClearPath deletes its pictures and its routes, and saves no more pictures from it. Your Ring camera keeps working as before."),
            t("Stop using it"),
            () => update({ off: true }, t("ClearPath no longer uses {name}.", camera)),
            showList,
          ),
        ),
      "link",
    ),
  );
  part.append(actions);
  return part;
}

function showList() {
  history.replaceState(null, "", "/routes");
  $("routes").replaceChildren(...cameras.map(cameraPart));
  $("add-camera").onclick = showChoose;
  show("saved");
  showConditions();
}

/** Adds what Ring says about each camera, once it answers. The list is useful without it. */
async function showConditions() {
  const atRing = await ringCameras().catch(() => null);
  if (!atRing) return;
  for (const part of document.querySelectorAll("#routes > .camera")) {
    const there = atRing.find((c) => c.id === part.dataset.device);
    const place = part.querySelector(".condition");
    const gone = t("Ring doesn't list this camera for ClearPath any more, so no new pictures arrive. To add it again, open the Ring Appstore in the Ring app, then My Apps and ClearPath.");
    place.replaceChildren(...(there ? condition(there) : [element("span", { className: "hint" }, gone)]));
    place.hidden = !place.childElementCount;
  }
}

// ── Start ────────────────────────────────────────────────────────────────

$("band").style.height = `${TOP_BAND * 100}%`;
$("remove-corner").onclick = removeCorner;
$("reset").onclick = () => {
  drawing.points = drawing.start.map((p) => [...p]);
  drawing.selected = null;
  renderHandles();
};
$("approve").onchange = () => ($("save").disabled = !canSave());
$("save").onclick = save;
$("other-picture").onclick = () => showPick(drawing.camera.id, drawing.route);

load()
  .then(() => {
    // Home links to one route: /routes#camera=…&route=…
    // With &update=1, also in the notification that the camera moved, it goes straight to updating it.
    const wanted = new URLSearchParams(location.hash.slice(1));
    const place = find(wanted.get("camera"), wanted.get("route"));
    if (wanted.has("update") && place?.route.status?.problem === "moved") updateRoute(place.camera, place.route);
    else if (allRoutes().length) showSaved(wanted.get("camera"), wanted.get("route"));
    else if (cameras.some((c) => c.off) && !cameras.some((c) => c.chosen)) showList();
    else showPick();
  })
  .catch((error) => {
    $("loading").hidden = true;
    say(error.message);
  });

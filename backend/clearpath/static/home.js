// Home: how the route is now, and what to do about it.
import { $, api, button, dayName, element, icon, imageUrl, say, send, stage, tag, timeOf, when } from "./app.js";
import { routeState } from "./route-state.js";
import { taskTag, taskText } from "./tasks.js";

const SCENES = { clear: "clear", attention: "attention", problem: "waiting", setup: "waiting", waiting: "waiting" };
const URGENCY = ["attention", "problem", "setup", "waiting", "clear"]; // worst first

const link = (text, href, className = "") => element("a", { className: `button ${className}`, href }, text);

const routeLink = (camera, route) => `/routes#${new URLSearchParams({ camera: camera.id, route: route.id })}`;

function hero(state, camera) {
  const words = element("div", {}, element("h1", {}, state.title), element("p", {}, state.text));
  const actions = {
    setup: () => link(camera?.pictures.length ? "Choose a picture" : "Get started", "/routes"),
    attention: () => link("See where", "#attention"),
    problem: () => link("Go to the route", "/routes"),
  }[state.kind];
  if (actions) words.append(element("div", { className: "actions" }, actions()));
  return element("div", { className: "hero" }, element("img", { alt: "", src: `/static/scene-${SCENES[state.kind]}.svg` }), words);
}

/** What to do about it. When family can see it too, everyone sees who is on it. */
function whatNow(found, { tasks, helpers }) {
  const nothing = element("p", { className: "note" }, "Moved it? There's nothing to press. This goes away when your camera next sees the route clear.");
  if (!helpers && !tasks[found.id]) return [nothing];
  const task = tasks[found.id] ?? { state: "open" };
  const change = (action) => async () => {
    let problem = "";
    try {
      await send("POST", "/api/tasks", { finding: found.id, action });
    } catch (error) {
      problem = error.message;
    }
    await refresh();
    if (problem) say(problem);
  };
  const actions = element("div", { className: "actions" });
  if (task.state === "open") actions.append(button("I'll take care of it", change("handle")));
  if (task.state !== "resolved") actions.append(button("It's been moved", change("resolve"), "secondary"));
  if (task.state === "handling") actions.append(button(task.yours ? "I can't after all" : "Let someone else do it", change("release"), "secondary"));
  return [element("p", { className: "note" }, taskText(task)), ...(actions.childElementCount ? [actions] : [])];
}

function attentionCard(camera, route, found, family) {
  const task = family.tasks[found.id];
  const picture = stage({
    src: imageUrl("picture", camera.id, found.seen_ms),
    alt: "Newest picture of the walking route, with a yellow box around the possible obstruction",
    box: found.box,
    onerror: () => picture.remove(), // deleted after 7 days
  });
  return element(
    "section",
    { className: "card" },
    task ? taskTag(task) : tag("Possible obstruction", "alert", "attention"),
    ...(route.where ? [element("h3", {}, route.where)] : []),
    picture,
    element("p", {}, `Here since ${when(found.first_ms)}. Last seen ${when(found.seen_ms)}.`),
    ...whatNow(found, family),
    element("div", { className: "actions" }, link("Open the route", routeLink(camera, route), "secondary")),
  );
}

function row(href, iconName, title, text) {
  return element(
    "li",
    {},
    element("a", { className: "row", href }, icon(iconName), element("span", {}, element("strong", {}, title), text), icon("next")),
  );
}

function lastFinding(findings) {
  const [last] = findings;
  if (!last) return "Nothing flagged yet";
  const day = dayName(last.flagged_ms);
  return `Last flagged ${day === "Today" || day === "Yesterday" ? day.toLowerCase() : day} at ${timeOf(last.flagged_ms)}`;
}

/** One answer for all routes: the most urgent one, and which route it is about. */
function overall(states) {
  const [{ route, state }] = states;
  if (states.length === 1) return state;
  if (state.kind === "attention") {
    // Counts routes, not things: where two routes cross, one thing is on both.
    const count = states.filter((s) => s.state.kind === "attention").length;
    if (count > 1) return { ...state, title: `Something may be in the way on ${count} routes`, text: "See each one below." };
  }
  if (state.kind === "clear") {
    const oldest = Math.min(...states.map((s) => s.route.status.checked_ms));
    const watching = states.some((s) => s.route.status.watching);
    return { ...state, title: watching ? "Nothing flagged right now" : "Your routes look clear", text: `All checked since ${when(oldest)}.` };
  }
  return { ...state, text: `${route.where}. ${state.text}` };
}

async function show() {
  const [{ cameras }, { findings }, family] = await Promise.all([api("/api/cameras"), api("/api/history"), api("/api/tasks")]);
  const places = cameras.flatMap((camera) => camera.routes.map((route) => ({ camera, route, state: routeState({ route }) })));
  const states = [...places].sort((a, b) => URGENCY.indexOf(a.state.kind) - URGENCY.indexOf(b.state.kind));
  const [first] = states;
  const parts = [first ? hero(overall(states), first.camera) : hero(routeState({ route: null }), cameras.find((c) => c.pictures.length))];

  const flagged = states.flatMap(({ camera, route }) =>
    (route.status?.obstructions ?? []).map((found) => attentionCard(camera, route, found, family)),
  );
  if (flagged.length) parts.push(element("div", { id: "attention" }, element("h2", {}, "Please take a look"), ...flagged));
  for (const place of states) {
    const { route, state } = place;
    const problem = state.problem ?? (state.kind === "problem" && place !== first ? state : null);
    if (!problem) continue;
    const title = route.where ? `${route.where}: ${problem.title}. ` : `${problem.title}. `;
    parts.push(element("p", { className: "note attention" }, element("strong", {}, title), problem.text));
  }
  if (places.length) {
    const rows =
      places.length === 1
        ? [row("/routes", "route", "Your walking route", "See it, or change where it goes")]
        : places.map(({ camera, route, state }) => row(routeLink(camera, route), "route", route.where, state.title));
    parts.push(
      element("h2", {}, places.length === 1 ? "Look closer" : "Your walking routes"),
      element("ul", { className: "rows" }, ...rows, row("/history", "history", "History", lastFinding(findings))),
    );
  }
  $("home").replaceChildren(...parts);
}

async function refresh() {
  try {
    await show();
    say("");
  } catch (error) {
    if (!$("home").querySelector(".hero")) $("home").replaceChildren();
    say(error.message);
  }
}

refresh();
// Coming back to the tab later should show how things are now.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});

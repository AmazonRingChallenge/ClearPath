// Home: how the route is now, and what to do about it.
import { $, api, button, dayName, element, icon, imageUrl, say, send, stage, tag, timeOf, when } from "./app.js";
import { routeState } from "./route-state.js";
import { taskTag, taskText } from "./tasks.js";

const SCENES = { clear: "clear", attention: "attention", problem: "waiting", setup: "waiting", waiting: "waiting" };
const URGENCY = ["attention", "problem", "setup", "waiting", "clear"]; // worst first

const link = (text, href, className = "") => element("a", { className: `button ${className}`, href }, text);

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
function whatNow(finding, { tasks, helpers }) {
  const nothing = element("p", { className: "note" }, "Moved it? There's nothing to press. This goes away when your camera next sees the route clear.");
  if (!finding || !(helpers || tasks[finding.id])) return [nothing];
  const task = tasks[finding.id] ?? { state: "open" };
  const change = (action) => async () => {
    let problem = "";
    try {
      await send("POST", "/api/tasks", { finding: finding.id, action });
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

function attentionCard(camera, name, found, finding, family) {
  const task = finding && family.tasks[finding.id];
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
    picture,
    element("p", {}, `${name}Here since ${when(found.first_ms)}. Last seen ${when(found.seen_ms)}.`),
    ...whatNow(finding, family),
    element("div", { className: "actions" }, link("Open the route", "/routes", "secondary")),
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

async function show() {
  const [{ cameras }, { findings }, family] = await Promise.all([api("/api/cameras"), api("/api/history"), api("/api/tasks")]);
  const findingOf = (camera, found) => findings.find((f) => !f.ended && f.camera === camera.id && f.first_ms === found.first_ms && String(f.box) === String(found.box));
  // A camera without a route isn't a task once another one has a route.
  const used = cameras.some((c) => c.route) ? cameras.filter((c) => c.route) : cameras.slice(0, 1);
  const states = used.map((camera) => ({ camera, state: routeState(camera) }));
  states.sort((a, b) => URGENCY.indexOf(a.state.kind) - URGENCY.indexOf(b.state.kind));
  const worst = states[0] ?? { state: routeState({ route: null }) };
  const name = (camera) => (cameras.length > 1 ? `Camera ${cameras.indexOf(camera) + 1}: ` : "");

  const parts = [hero(worst.state, worst.camera)];
  const flagged = states.flatMap(({ camera }) =>
    (camera.route?.status?.obstructions ?? []).map((found) => attentionCard(camera, name(camera), found, findingOf(camera, found), family)),
  );
  if (flagged.length) parts.push(element("div", { id: "attention" }, element("h2", {}, "Please take a look"), ...flagged));
  const notes = states
    .map(({ camera, state }) => ({ camera, problem: state.problem ?? (state.kind === "problem" && camera !== worst.camera ? state : null) }))
    .filter(({ problem }) => problem);
  for (const { camera, problem } of notes) {
    parts.push(element("p", { className: "note attention" }, element("strong", {}, `${name(camera)}${problem.title}. `), problem.text));
  }
  if (cameras.some((c) => c.route)) {
    parts.push(
      element("h2", {}, "Look closer"),
      element(
        "ul",
        { className: "rows" },
        row("/routes", "route", "Your walking route", "See it, or change where it goes"),
        row("/history", "history", "History", lastFinding(findings)),
      ),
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

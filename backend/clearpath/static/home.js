// Home: how the route is now, and what to do about it.
import { $, api, button, dayName, element, icon, imageUrl, say, send, sentence, stage, swap, tag, timeOf, when } from "./app.js";
import { celebrate, justCleared } from "./celebrate.js";
import { clearPicture, compare } from "./compare.js";
import { addDays, daysBetween, dayState, quietSince } from "./days.js";
import { live } from "./live.js";
import { routeState } from "./route-state.js";
import { taskTag, taskText } from "./tasks.js";

const SCENES = { clear: "clear", attention: "attention", problem: "waiting", setup: "waiting", waiting: "waiting" };
const SIMPLE = document.documentElement.dataset.layout === "simple";
const HISTORY_DAYS = 30; // how long findings are kept (FINDING_DAYS on the server)
const URGENCY = ["attention", "problem", "setup", "waiting", "clear"]; // worst first

const link = (text, href, className = "") => element("a", { className: `button ${className}`, href }, text);

function hero(state) {
  const words = element("div", {}, element("h1", {}, state.title), element("p", {}, state.text));
  const actions = {
    setup: () => link("Start setup", "/setup"),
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
  const clear = clearPicture(camera, found.first_ms);
  const picture = compare({
    before: clear && imageUrl("reference", camera.id, clear),
    src: imageUrl("picture", camera.id, found.seen_ms),
    alt: "Newest picture of the walking route, with a yellow box around the possible obstruction",
    box: found.box,
    onerror: () => [picture, hint].forEach((el) => el.remove()), // deleted after 7 days
  });
  const hint = element("p", { className: "hint", hidden: !clear }, "Drag across the picture to compare it with your clear route.");
  return element(
    "section",
    { className: "card" },
    task ? taskTag(task) : tag("Possible obstruction", "alert", "attention"),
    picture,
    hint,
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

/** The days in a row without anything flagged, with the last seven as dots. */
function streak(findings, sinceMs) {
  const since = quietSince(findings, sinceMs);
  const days = since === null ? 0 : daysBetween(since, Date.now());
  if (days < 1) return [];
  const week = element("ul", { className: "week", ariaHidden: "true" });
  for (let back = 6; back >= 0; back--) {
    const day = addDays(Date.now(), -back);
    const letter = new Date(day).toLocaleDateString(undefined, { weekday: "narrow" });
    week.append(element("li", {}, letter, element("span", { className: `dot ${dayState(day, findings, sinceMs)}` })));
  }
  const date = new Date(since).toLocaleDateString(undefined, { month: "long", day: "numeric" });
  return [
    element(
      "section",
      { className: "card streak" },
      element("span", { className: "number" }, days > HISTORY_DAYS ? `${HISTORY_DAYS}+` : String(days)),
      element("div", {}, element("h2", {}, days === 1 ? "day clear" : "days clear"), element("p", {}, `Nothing flagged since ${date}.`)),
      week,
    ),
  ];
}

const ENDED = { cleared: "Cleared", dismissed: "Not an obstruction", restarted: "Watching restarted" };

function recent(findings) {
  if (!findings.length) return [];
  const rows = findings.slice(0, 4).map((f) =>
    row("/history", f.ended ? "check" : "alert", sentence(when(f.flagged_ms)), f.ended ? `${ENDED[f.ended]} ${when(f.ended_ms)}` : "Still there"),
  );
  return [element("h2", {}, "Recent history"), element("ul", { className: "rows" }, ...rows)];
}

let pictureOpen = false; // in simple view

/** Simple view: how it is, in one look, and one thing to press. */
function simpleHome(state, camera) {
  const signs = { clear: "check", attention: "alert", problem: "camera", setup: "route", waiting: "history" };
  const parts = [
    element("div", { className: `sign ${state.kind}` }, icon(signs[state.kind])),
    element("h1", {}, state.title),
    element("p", {}, state.text),
  ];
  const checkAgain = button("Check again", async () => {
    await refresh();
    if ($("message").hidden) say("This is the latest.", "");
  });
  const found = camera?.route?.status?.obstructions[0];
  if (state.kind === "setup") parts.push(link("Start setup", "/setup"));
  else if (state.kind === "problem") parts.push(link("Go to the route", "/routes"));
  else if (found && !pictureOpen) {
    const open = () => {
      pictureOpen = true;
      refresh();
    };
    parts.push(button("Show me where", open));
  } else if (found) {
    const picture = stage({
      src: imageUrl("picture", camera.id, found.seen_ms),
      alt: "Newest picture of the walking route, with a yellow box around the possible obstruction",
      box: found.box,
      onerror: () => picture.replaceWith(element("p", {}, "The picture is no longer available.")),
    });
    parts.push(picture, checkAgain);
  } else parts.push(checkAgain);
  return element("div", { className: "simple-home" }, ...parts);
}

let drawn = false; // whether the page has shown something yet

function put(content, title, cleared) {
  const change = () => {
    $("home").replaceChildren(content);
    if (cleared) celebrate($("home"));
  };
  if (drawn) swap(change);
  else change();
  drawn = true;
  // Read out by screen readers, but only when it's news.
  const news = cleared ? `Cleared. ${title}` : title;
  if ($("status").textContent !== news) $("status").textContent = news;
}

async function show() {
  const [{ cameras }, { findings, since_ms }, family] = await Promise.all([api("/api/cameras"), api("/api/history"), api("/api/tasks")]);
  const findingOf = (camera, found) => findings.find((f) => !f.ended && f.camera === camera.id && f.first_ms === found.first_ms && String(f.box) === String(found.box));
  // A camera without a route isn't a task once another one has a route.
  const used = cameras.some((c) => c.route) ? cameras.filter((c) => c.route) : cameras.slice(0, 1);
  const states = used.map((camera) => ({ camera, state: routeState(camera) }));
  states.sort((a, b) => URGENCY.indexOf(a.state.kind) - URGENCY.indexOf(b.state.kind));
  const worst = states[0] ?? { state: routeState({ route: null }) };
  const name = (camera) => (cameras.length > 1 ? `Camera ${cameras.indexOf(camera) + 1}: ` : "");

  const cleared = justCleared(findings) && worst.state.kind === "clear";
  if (worst.state.kind !== "attention") pictureOpen = false;
  if (SIMPLE) {
    put(simpleHome(worst.state, worst.camera), worst.state.title, cleared);
    return;
  }

  const parts = [hero(worst.state)];
  if (cleared) parts.push(element("p", { className: "note" }, "The spot that was flagged looks clear again."));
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
  const quiet = states.every(({ state }) => state.kind === "clear") ? streak(findings, since_ms) : [];
  const side = [...quiet, ...recent(findings)];
  const columns = [element("div", {}, ...parts), ...(side.length ? [element("aside", {}, ...side)] : [])];
  put(element("div", { className: side.length ? "columns" : "" }, ...columns), worst.state.title, cleared);
}

async function refresh() {
  try {
    await show();
    say("");
  } catch (error) {
    if (!drawn) $("home").replaceChildren();
    say(error.message);
  }
}

await refresh();
live(refresh);

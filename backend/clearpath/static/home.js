// Home: how the route is now, and what to do about it.
import { $, api, button, element, icon, imageUrl, say, send, locale, sentence, stage, swap, t, tag, when } from "./app.js";
import { celebrate, justCleared } from "./celebrate.js";
import { clearPicture, compare } from "./compare.js";
import { addDays, daysBetween, dayState, quietSince } from "./days.js";
import { live } from "./live.js";
import { wrong } from "./mistake.js";
import { routeState } from "./route-state.js";
import { obstruction, taskTag, taskText } from "./tasks.js";

const SCENES = { clear: "clear", attention: "attention", problem: "waiting", setup: "waiting", waiting: "waiting" };
const SIMPLE = document.documentElement.dataset.layout === "simple";
const HISTORY_DAYS = 30; // how long findings are kept (FINDING_DAYS on the server)
const URGENCY = ["attention", "problem", "setup", "waiting", "clear"]; // worst first

const link = (text, href, className = "") => element("a", { className: `button ${className}`, href }, text);

/** Where to go about a route that can't be checked. */
const problemLink = (state, { camera, route }) =>
  state.moved ? link(t("Update the route"), `${routeLink(camera, route)}&update=1`) : link(t("Go to the route"), "/routes");

const routeLink = (camera, route) => `/routes#${new URLSearchParams({ camera: camera.id, route: route.id })}`;

function hero(state, place) {
  const words = element("div", {}, element("h1", {}, state.title), element("p", {}, state.text));
  const actions = {
    setup: () => link(t("Start setup"), "/setup"),
    attention: () => link(t("See where"), "#attention"),
    problem: () => problemLink(state, place),
  }[state.kind];
  if (actions) words.append(element("div", { className: "actions" }, actions()));
  return element("div", { className: "hero" }, element("img", { alt: "", src: `/static/scene-${SCENES[state.kind]}.svg` }), words);
}

/** What to do about it. When family can see it too, everyone sees who is on it. */
function whatNow(found, { tasks, helpers }) {
  const nothing = element("p", { className: "note" }, t("Moved it? There's nothing to press. This goes away when your camera next sees the route clear."));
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
  if (task.state === "open") actions.append(button(t("I'll take care of it"), change("handle")));
  if (task.state !== "resolved") actions.append(button(t("It's been moved"), change("resolve"), "secondary"));
  if (task.state === "handling") actions.append(button(task.yours ? t("I can't after all") : t("Let someone else do it"), change("release"), "secondary"));
  return [element("p", { className: "note" }, taskText(task)), ...(actions.childElementCount ? [actions] : [])];
}

function attentionCard(camera, route, found, family) {
  const task = family.tasks[found.id];
  const clear = clearPicture({ route }, found.first_ms);
  const picture = compare({
    before: clear && imageUrl("reference", camera.id, clear),
    src: imageUrl("picture", camera.id, found.seen_ms),
    alt: t("Newest picture of the walking route, with a yellow box around the possible obstruction"),
    box: found.box,
    onerror: () => [picture, hint].forEach((el) => el.remove()), // deleted after 7 days
  });
  const hint = element("p", { className: "hint", hidden: !clear }, t("Drag across the picture to compare it with your clear route."));
  return element(
    "section",
    { className: "card" },
    task ? taskTag(task) : tag(obstruction(found), "alert", "attention"),
    ...(task && found.name ? [element("h3", {}, obstruction(found))] : []),
    ...(route.where ? [element("h3", {}, route.where)] : []),
    picture,
    hint,
    element("p", {}, t("Here since {since}. Last seen {seen}.", { since: when(found.first_ms), seen: when(found.seen_ms) })),
    ...whatNow(found, family),
    element("div", { className: "actions" }, link(t("Open the route"), routeLink(camera, route), "secondary")),
    wrong(found, refresh),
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
  if (!last) return t("Nothing flagged yet");
  return t("Last flagged {when}", { when: when(last.flagged_ms) });
}

/** One answer for all routes: the most urgent one, and which route it is about. */
function overall(states) {
  const [{ route, state }] = states;
  if (states.length === 1) return state;
  if (state.kind === "attention") {
    // Counts routes, not things: where two routes cross, one thing is on both.
    const count = states.filter((s) => s.state.kind === "attention").length;
    if (count > 1) return { ...state, title: t("Something may be in the way on {count} routes", { count }), text: t("See each one below.") };
  }
  if (state.kind === "clear") {
    const oldest = Math.min(...states.map((s) => s.route.status.checked_ms));
    const watching = states.some((s) => s.route.status.watching);
    return { ...state, title: watching ? t("Nothing flagged right now") : t("Your routes look clear"), text: t("All checked since {when}.", { when: when(oldest) }) };
  }
  return { ...state, text: `${route.where}. ${state.text}` };
}

/** Something that keeps turning up, and what might help. */
function tip({ id, title, text, link: more }) {
  const hide = button(t("Not now"), async () => {
    try {
      await send("POST", "/api/habits/hide", { id });
      await refresh();
    } catch (error) {
      say(error.message);
    }
  }, "secondary");
  return element(
    "section",
    { className: "card" },
    tag(t("A tip for your home"), "home"),
    element("h2", {}, title),
    element("p", {}, text),
    element("div", { className: "actions" }, ...(more ? [link(more[1], more[0], "secondary")] : []), hide),
  );
}

/** The days in a row without anything flagged, with the last seven as dots. */
function streak(findings, sinceMs) {
  const since = quietSince(findings, sinceMs);
  const days = since === null ? 0 : daysBetween(since, Date.now());
  if (days < 1) return [];
  const week = element("ul", { className: "week", ariaHidden: "true" });
  for (let back = 6; back >= 0; back--) {
    const day = addDays(Date.now(), -back);
    const letter = new Date(day).toLocaleDateString(locale, { weekday: "narrow" });
    week.append(element("li", {}, letter, element("span", { className: `dot ${dayState(day, findings, sinceMs)}` })));
  }
  const date = new Date(since).toLocaleDateString(locale, { month: "long", day: "numeric" });
  return [
    element(
      "section",
      { className: "card streak" },
      element("span", { className: "number" }, days > HISTORY_DAYS ? `${HISTORY_DAYS}+` : String(days)),
      element("div", {}, element("h2", {}, days === 1 ? t("day clear") : t("days clear")), element("p", {}, t("Nothing flagged since {date}.", { date }))),
      week,
    ),
  ];
}

const ENDED = { cleared: t("Cleared"), dismissed: t("Not an obstruction"), restarted: t("Watching restarted"), removed: t("Route removed") };

function recent(findings) {
  if (!findings.length) return [];
  const rows = findings.slice(0, 4).map((f) =>
    row("/history", f.ended ? "check" : "alert", sentence(when(f.flagged_ms)), `${f.where ? `${f.where}. ` : ""}${f.name ? `${sentence(t(f.name))}. ` : ""}${f.ended ? `${ENDED[f.ended]} ${when(f.ended_ms)}` : t("Still there")}`),
  );
  return [element("h2", {}, t("Recent history")), element("ul", { className: "rows" }, ...rows)];
}

let pictureOpen = false; // in simple view

/** Simple view: how it is, in one look, and one thing to press. */
function simpleHome(state, place) {
  const signs = { clear: "check", attention: "alert", problem: "camera", setup: "route", waiting: "history" };
  const parts = [
    element("div", { className: `sign ${state.kind}` }, icon(signs[state.kind])),
    element("h1", {}, state.title),
    element("p", {}, state.text),
  ];
  const checkAgain = button(t("Check again"), async () => {
    await refresh();
    if ($("message").hidden) say(t("This is the latest."), "");
  });
  const found = place?.route.status?.obstructions[0];
  if (state.kind === "setup") parts.push(link(t("Start setup"), "/setup"));
  else if (state.kind === "problem") parts.push(problemLink(state, place));
  else if (found && !pictureOpen) {
    const open = () => {
      pictureOpen = true;
      refresh();
    };
    parts.push(button(t("Show me where"), open));
  } else if (found) {
    const picture = stage({
      src: imageUrl("picture", place.camera.id, found.seen_ms),
      alt: t("Newest picture of the walking route, with a yellow box around the possible obstruction"),
      box: found.box,
      onerror: () => picture.replaceWith(element("p", {}, t("The picture is no longer available."))),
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
  const news = cleared ? `${t("Cleared")}. ${title}` : title;
  if ($("status").textContent !== news) $("status").textContent = news;
}

async function show() {
  const [{ cameras }, { findings, since_ms }, family, { habits }] = await Promise.all([
    api("/api/cameras"),
    api("/api/history"),
    api("/api/tasks"),
    api("/api/habits"),
  ]);
  const places = cameras.flatMap((camera) => camera.routes.map((route) => ({ camera, route, state: routeState({ route }) })));
  const states = [...places].sort((a, b) => URGENCY.indexOf(a.state.kind) - URGENCY.indexOf(b.state.kind));
  const [first] = states;
  const state = first ? overall(states) : routeState({ route: null });

  const cleared = justCleared(findings) && state.kind === "clear";
  if (state.kind !== "attention") pictureOpen = false;
  if (SIMPLE) {
    put(simpleHome(state, first), state.title, cleared);
    return;
  }

  const parts = [hero(state, first)];
  if (cleared) parts.push(element("p", { className: "note" }, t("The spot that was flagged looks clear again.")));
  const flagged = states.flatMap(({ camera, route }) =>
    (route.status?.obstructions ?? []).map((found) => attentionCard(camera, route, found, family)),
  );
  if (flagged.length) parts.push(element("div", { id: "attention" }, element("h2", {}, t("Please take a look")), ...flagged));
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
        ? [row("/routes", "route", t("Your walking route"), t("See it, or change where it goes"))]
        : places.map(({ camera, route, state }) => row(routeLink(camera, route), "route", route.where, state.title));
    parts.push(
      element("h2", {}, places.length === 1 ? t("Look closer") : t("Your walking routes")),
      element("ul", { className: "rows" }, ...rows, row("/history", "history", t("History"), lastFinding(findings))),
    );
  }
  const quiet = states.every(({ state }) => state.kind === "clear") ? streak(findings, since_ms) : [];
  const side = [...quiet, ...habits.map(tip), ...recent(findings)];
  const columns = [element("div", {}, ...parts), ...(side.length ? [element("aside", {}, ...side)] : [])];
  put(element("div", { className: side.length ? "columns" : "" }, ...columns), state.title, cleared);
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

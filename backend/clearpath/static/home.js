// Home: how the route is now, and what to do about it.
import { $, api, briefly, button, element, icon, imageUrl, keepingFocus, say, send, locale, sentence, stage, swap, t, tag, when } from "./app.js";
import { celebrate, justCleared } from "./celebrate.js";
import { clearPicture, compare } from "./compare.js";
import { addDays, daysBetween, dayState, quietSince } from "./days.js";
import { live } from "./live.js";
import { wrong } from "./mistake.js";
import { outOfTouch, refused, routeState } from "./route-state.js";
import { obstruction, taskTag, taskText, thing, thingIcon } from "./tasks.js";

const SIGNS = { clear: "check", attention: "alert", problem: "camera", setup: "route", waiting: "history" };
const SIMPLE = document.documentElement.dataset.layout === "simple";
const HISTORY_DAYS = 30; // how long findings are kept (FINDING_DAYS on the server)
const URGENCY = ["attention", "problem", "setup", "waiting", "clear"]; // worst first

const link = (text, href, className = "") => element("a", { className: `button ${className}`, href }, text);

/** Where to go about a route that can't be checked. */
const problemLink = (state, { camera, route } = {}) =>
  state.refused ? link(t("Help"), "/support", "secondary") : state.moved ? link(t("Update the route"), `${routeLink(camera, route)}&update=1`) : link(t("Go to the route"), "/routes");

const routeLink = (camera, route) => `/routes#${new URLSearchParams({ camera: camera.id, route: route.id })}`;

/** The answer, in one look: at the top of the page, above the picture it is about. */
function headline(state) {
  return element(
    "header",
    { className: `headline ${state.kind}` },
    element("span", { className: "badge" }, icon(SIGNS[state.kind])),
    element("div", {}, element("h1", {}, state.title), element("p", {}, state.text)),
  );
}

/** The bar under a picture: which camera, and when. A camera without a name of its own can get one here. */
function caption(camera, text, ...more) {
  const bar = element("div", { className: "caption" });
  const normal = () => {
    const name = camera.named ? [] : [button(t("Name this camera"), rename, "link")];
    bar.replaceChildren(element("div", {}, element("p", {}, element("strong", {}, camera.name), text), ...name), ...more);
  };
  function rename() {
    const input = element("input", { type: "text", maxLength: 40, required: true, autocomplete: "off", placeholder: t("For example, Bedroom") });
    const form = element(
      "form",
      { className: "naming" },
      element("label", { className: "field" }, t("Name of this camera"), input),
      element("div", { className: "actions" }, element("button", {}, t("Save name")), button(t("Cancel"), normal, "secondary")),
    );
    form.onsubmit = async (event) => {
      event.preventDefault();
      try {
        await send("POST", "/api/camera", { camera: camera.id, name: input.value });
        await refresh();
      } catch (error) {
        say(error.message);
      }
    };
    bar.replaceChildren(form);
    input.focus();
  }
  normal();
  return bar;
}

/** The route as the camera last saw it. Falls back to the approved picture once newer ones are deleted. */
function viewCard({ camera, route, state }) {
  const checked = route.status?.checked_ms;
  // The picture the answer is about. If that one is gone or couldn't be checked, the newest.
  const newest = state.kind === "clear" && camera.pictures.includes(checked) ? checked : camera.pictures[0];
  const card = element("section", { className: "card view" });
  const show = (kind, takenMs) => {
    // After the camera moved, the route isn't where it was drawn any more.
    const marked = kind === "reference" || !state.moved;
    const picture = stage({
      src: imageUrl(kind, camera.id, takenMs),
      alt: marked ? t("Picture from your camera with the walking route marked in green") : t("Picture from your camera"),
      route: marked ? route.points : null,
      onerror: () => (kind === "picture" ? show("reference", route.taken_ms) : card.remove()),
    });
    const text = kind === "picture" ? sentence(when(takenMs)) : t("Your clear picture, {when}", { when: when(takenMs) });
    card.replaceChildren(picture, caption(camera, text, link(t("Open the route"), routeLink(camera, route), "secondary small")));
  };
  if (newest) show("picture", newest);
  else show("reference", route.taken_ms);
  return card;
}

/** Before there is a route: what setting one up takes. */
/** A made-up home, for someone who hasn't marked a route yet (sample.py). */
const sampleHome = () =>
  element("form", { method: "post", action: "/sample" }, element("button", { className: "secondary" }, t("Open the sample home")));

function setupCard() {
  const steps = [t("Choose a picture"), t("Draw your route"), t("Turn on alerts")];
  return element(
    "section",
    { className: "card" },
    element("ol", { className: "steps" }, ...steps.map((step) => element("li", {}, step))),
    element("div", { className: "actions" }, link(t("Start setup"), "/setup"), sampleHome()),
  );
}

/** What to do about it. When family can see it too, everyone sees who is on it. */
function whatNow(found, { tasks, helpers }) {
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
  // One main button. Saying who is on it only matters when there is someone else to tell.
  const claim = helpers && task.state === "open";
  if (claim) actions.append(button(t("I'll take care of it"), change("handle")));
  if (task.state !== "resolved") actions.append(button(t("It's been moved"), change("resolve"), claim ? "secondary" : ""));
  if (task.state === "handling") actions.append(button(task.yours ? t("I can't after all") : t("Let someone else do it"), change("release"), "secondary"));
  const alone = !helpers && task.state === "open";
  return { text: alone ? t("This goes away by itself when your camera next sees the route clear.") : taskText(task), actions };
}

let comparing = null; // the finding whose picture is being compared, so it stays that way when the page redraws

/** `only` when the headline already says what and where it is. */
function attentionCard({ camera, route }, found, family, only) {
  const task = family.tasks[found.id];
  const clear = clearPicture({ route }, found.first_ms);
  const card = element("section", { className: "card view" });
  card.dataset.key = found.id;
  const facts = {
    src: imageUrl("picture", camera.id, found.seen_ms),
    alt: t("Newest picture of the walking route, with a box around the possible obstruction"),
    box: found.box,
    label: thing(found),
  };
  const place = element("div", {});
  const toggle = button("", () => {
    comparing = comparing === found.id ? null : found.id;
    draw();
  }, "secondary small");
  const draw = () => {
    const on = clear && comparing === found.id;
    toggle.textContent = on ? t("Stop comparing") : t("Compare");
    const onerror = () => [place, toggle].forEach((el) => el.remove()); // deleted after 7 days
    place.replaceChildren(
      on ? compare({ ...facts, before: imageUrl("reference", camera.id, clear), onerror }) : stage({ ...facts, onerror }),
      ...(on ? [element("p", { className: "hint" }, t("Drag across the picture to compare it with your clear route."))] : []),
    );
  };
  draw();
  const { text, actions } = whatNow(found, family);
  card.append(
    place,
    caption(camera, sentence(when(found.seen_ms)), ...(clear ? [toggle] : [])),
    element(
      "div",
      { className: "body" },
      ...(only ? [] : [element("h2", {}, obstruction(found)), ...(route.where ? [element("h3", {}, route.where)] : [])]),
      ...(task ? [taskTag(task)] : []),
      ...(only ? [] : [element("p", {}, sinceText(found))]),
      element("div", { className: "act" }, ...(actions.childElementCount ? [actions] : []), element("p", { className: "hint" }, text)),
      element("div", { className: "more" }, link(t("Open the route"), routeLink(camera, route), "link"), wrong(found, refresh)),
    ),
  );
  return card;
}

const sinceText = (found) => t("Here since {since}. Last seen {seen}.", { since: when(found.first_ms), seen: when(found.seen_ms) });

/** With several routes: each as a picture that opens it. */
function routeTile({ camera, route, state }) {
  const img = element("img", { alt: "", className: "loading", src: imageUrl("reference", camera.id, route.taken_ms) });
  img.onload = img.onerror = () => img.classList.remove("loading");
  return element(
    "a",
    { className: "picture tile", href: routeLink(camera, route) },
    img,
    element("span", { className: state.kind }, icon(SIGNS[state.kind]), element("span", {}, element("strong", {}, route.where), state.title)),
  );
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
    const watching = states.some((s) => s.route.status.watching || s.route.status.doubted);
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

/** The last seven days, and how many in a row nothing was flagged. */
function lately(findings, sinceMs, quiet) {
  if (!sinceMs) return [];
  const week = element("ul", { className: "week", ariaHidden: "true" });
  for (let back = 6; back >= 0; back--) {
    const day = addDays(Date.now(), -back);
    const letter = new Date(day).toLocaleDateString(locale, { weekday: "narrow" });
    const kind = dayState(day, findings, sinceMs);
    const mark = element("span", { className: `day-mark ${kind}` }, ...(kind === "none" ? [] : [icon(kind === "quiet" ? "check" : "bang")]));
    week.append(element("li", {}, mark, letter));
  }
  const since = quiet ? quietSince(findings, sinceMs) : null;
  const days = since === null ? 0 : daysBetween(since, Date.now());
  const top = [element("h2", {}, t("The last 7 days"))];
  if (days >= 1) {
    const date = new Date(since).toLocaleDateString(locale, { month: "long", day: "numeric" });
    top[0] = element("h2", {}, element("span", { className: "number" }, days > HISTORY_DAYS ? `${HISTORY_DAYS}+` : String(days)), " ", days === 1 ? t("day clear") : t("days clear"));
    top.push(element("p", {}, t("Nothing flagged since {date}.", { date })));
  }
  return [element("section", { className: "card streak" }, ...top, week)];
}

const ENDED = { cleared: t("Cleared"), dismissed: t("Not an obstruction"), restarted: t("Watching restarted"), removed: t("Route removed") };

function recent(findings) {
  if (!findings.length) return [];
  const rows = findings.slice(0, 4).map((f) =>
    element(
      "li",
      {},
      icon(thingIcon(f)),
      element("strong", {}, thing(f)),
      element("span", { className: f.ended || f.doubted ? "" : "open" }, f.doubted && f.ended !== "dismissed" ? t("Probably nothing") : f.ended ? ENDED[f.ended] : t("Still there")),
      element("span", { className: "hint" }, [f.where, briefly(f.flagged_ms)].filter(Boolean).join(" · ")),
    ),
  );
  return [
    element(
      "section",
      { className: "card" },
      element("div", { className: "card-top" }, element("h2", {}, t("Recent history")), element("a", { href: "/history" }, t("See all"))),
      element("ul", { className: "events" }, ...rows),
    ),
  ];
}

let pictureOpen = false; // in simple view

/** Simple view: how it is, in one look, and one thing to press. */
function simpleHome(state, place) {
  const parts = [
    element("div", { className: `sign ${state.kind}` }, icon(SIGNS[state.kind])),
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
      alt: t("Newest picture of the walking route, with a box around the possible obstruction"),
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
    keepingFocus($("home"), () => $("home").replaceChildren(content));
    if (cleared) celebrate($("home"));
  };
  if (drawn) swap(change);
  else change();
  drawn = true;
  // Read out by screen readers, but only when it's news.
  const news = cleared ? `${t("Cleared")}. ${title}` : title;
  if ($("status").textContent !== news) $("status").textContent = news;
}

let latest = null; // what the server said last
let silentSince = null; // when it last answered, if that's too long ago
let shown = ""; // the answers on the page, to notice when only the time has changed them

async function show() {
  latest = await Promise.all([api("/api/cameras"), api("/api/history"), api("/api/tasks"), api("/api/habits")]);
  silentSince = null;
  draw();
}

const answers = () => JSON.stringify([silentSince, latest[0].cameras.map((c) => c.routes.map((route) => routeState({ route })))]);

function draw() {
  const [{ cameras, refused: cutOff }, { findings, since_ms, home }, family, { habits }] = latest;
  shown = answers();
  const places = cameras.flatMap((camera) => camera.routes.map((route) => ({ camera, route, state: routeState({ route }) })));
  const states = [...places].sort((a, b) => URGENCY.indexOf(a.state.kind) - URGENCY.indexOf(b.state.kind));
  const [first] = states;
  let state = first ? overall(states) : routeState({ route: null });
  const urgent = state.kind === "attention";
  if (cutOff && !urgent) state = refused();
  const cleared = justCleared(findings, home) && state.kind === "clear";
  if (state.kind !== "attention") pictureOpen = false;
  if (SIMPLE) {
    if (silentSince) state = outOfTouch(state, silentSince);
    put(simpleHome(state, first), state.title, cleared);
    return;
  }

  const flagged = states.flatMap((place) => (place.route.status?.obstructions ?? []).map((found) => ({ place, found })));
  const only = flagged.length === 1;
  if (only) state.text = [first.route.where, t("Here since {since}.", { since: when(flagged[0].found.first_ms) })].filter(Boolean).join(". ");
  if (silentSince) state = outOfTouch(state, silentSince);
  const top = [headline(state)];
  if (state.kind === "problem") top.push(element("div", { className: "actions" }, problemLink(state, first)));
  if (state.quiet) top.push(element("div", { className: "actions" }, link(t("Why are there no pictures?"), "/support#no-pictures", "secondary")));
  if (cutOff && urgent) top.push(element("p", { className: "note attention" }, element("strong", {}, `${refused().title}. `), refused().text));
  if (cleared) top.push(element("p", { className: "note" }, t("The spot that was flagged looks clear again.")));
  const parts = [];
  if (!first) parts.push(setupCard());
  else if (flagged.length) parts.push(...flagged.map(({ place, found }) => attentionCard(place, found, family, only)));
  else parts.push(viewCard(first));
  for (const place of states) {
    const { route, state } = place;
    const problem = state.problem ?? (state.kind === "problem" && place !== first ? state : null);
    if (!problem) continue;
    const title = route.where ? `${route.where}: ${problem.title}. ` : `${problem.title}. `;
    parts.push(element("p", { className: "note attention" }, element("strong", {}, title), problem.text));
  }
  if (places.length > 1) parts.push(element("h2", {}, t("Your walking routes")), element("div", { className: "grid" }, ...places.map(routeTile)));
  const quiet = states.every(({ state }) => state.kind === "clear");
  const side = [...lately(findings, since_ms, quiet), ...habits.map(tip), ...recent(findings)];
  const columns = [element("div", {}, ...parts), ...(side.length ? [element("aside", {}, ...side)] : [])];
  put(element("div", {}, ...top, element("div", { className: side.length ? "columns" : "" }, ...columns)), state.title, cleared);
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
// Not while someone is typing a name or saying what was wrong: it would be gone.
const busy = () => $("home").querySelector(".naming, .wrong h3, .wrong select") !== null;
live(
  async () => {
    if (busy()) return false;
    await show();
    say("");
  },
  (since) => {
    if (!latest || busy()) return;
    silentSince = since;
    if (answers() !== shown) draw();
  },
);

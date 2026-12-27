// History: what was flagged, newest day first, and a calendar to pick a day from.
import { $, api, button, dayName, element, icon, imageUrl, say, sentence, swap, tag, timeOf, when } from "./app.js";
import { clearPicture, compare } from "./compare.js";
import { addDays, dayState, midnight, onDay, real } from "./days.js";
import { wrong } from "./mistake.js";

const ENDINGS = {
  cleared: (f) => `Seen clear ${when(f.ended_ms)}.`,
  dismissed: (f) => `Marked as wrong ${when(f.ended_ms)}.`,
  restarted: (f) => `ClearPath started watching afresh ${when(f.ended_ms)}, because the route or its clear pictures changed.`,
  removed: (f) => `The route was removed ${when(f.ended_ms)}.`,
};

const TAGS = {
  cleared: () => tag("Cleared", "check"),
  dismissed: () => tag("Not an obstruction", "check"),
  restarted: () => tag("Watching restarted", "history"),
  removed: () => tag("Route removed", "history"),
};

function entry(found, cameras, reload) {
  const route = cameras.find((c) => c.id === found.camera)?.routes.find((r) => r.id === found.route);
  // After "nothing was there" or a new route, the clear picture isn't the one this was compared with.
  const clear = found.ended === "dismissed" || found.ended === "restarted" ? null : clearPicture({ route }, found.first_ms);
  const picture = compare({
    before: clear && imageUrl("reference", found.camera, clear),
    now: found.ended ? "Then" : "Now",
    src: imageUrl("picture", found.camera, found.seen_ms),
    alt: "Picture of the walking route, with a yellow box around the possible obstruction",
    box: found.box,
    onerror: () => details.remove(), // pictures are deleted after 7 days
  });
  const details = element("details", {}, element("summary", {}, "Show the picture"), picture);
  return element(
    "section",
    { className: "card" },
    found.ended ? TAGS[found.ended]() : tag("Still there", "alert", "attention"),
    element("h3", {}, `${[found.where, found.name && sentence(found.name)].filter(Boolean).join(", ") || "Something"} flagged at ${timeOf(found.flagged_ms)}`),
    element(
      "p",
      {},
      `First seen ${when(found.first_ms)}. ${found.ended ? ENDINGS[found.ended](found) : `Last seen ${when(found.seen_ms)}.`}`,
    ),
    details,
    ...(found.ended === "dismissed" ? [] : [wrong(found, reload)]),
  );
}

function empty() {
  return element(
    "div",
    { className: "hero" },
    element("img", { alt: "", src: "/static/scene-clear.svg" }),
    element(
      "div",
      {},
      element("h2", {}, "Nothing flagged so far"),
      element("p", {}, "When something stays on your walking route, it will be listed here with the times it was seen."),
    ),
  );
}

// ── The calendar ─────────────────────────────────────────────────────────

const monthStart = (ms, move = 0) => new Date(new Date(ms).getFullYear(), new Date(ms).getMonth() + move, 1).getTime();

function calendar(data, state, change) {
  const first = Math.min(data.since_ms ?? Date.now(), ...data.findings.map((f) => f.flagged_ms));
  const move = (by, label) => {
    const go = button("", () => change({ month: monthStart(state.month, by) }), "secondary");
    const arrow = icon("next");
    if (by < 0) arrow.classList.add("back");
    go.append(arrow);
    go.setAttribute("aria-label", label);
    go.disabled = by < 0 ? state.month <= monthStart(first) : state.month >= monthStart(Date.now());
    return go;
  };
  const title = new Date(state.month).toLocaleDateString(undefined, { month: "long", year: "numeric" });
  const start = addDays(state.month, -new Date(state.month).getDay()); // the Sunday on or before the 1st
  const names = [...Array(7).keys()].map((i) => {
    const name = (weekday) => new Date(addDays(start, i)).toLocaleDateString(undefined, { weekday });
    return element("th", { scope: "col", abbr: name("long") }, name("narrow"));
  });
  const rows = [];
  for (let week = 0; week < 6; week++) {
    const days = [...Array(7).keys()].map((i) => addDays(start, week * 7 + i));
    if (monthStart(days[0]) > state.month) break;
    rows.push(element("tr", {}, ...days.map((day) => element("td", {}, ...cell(day, data, state, change)))));
  }
  return [
    element("div", { className: "month" }, move(-1, "Month before"), element("h2", {}, title), move(1, "Next month")),
    element(
      "table",
      { className: "calendar" },
      element("caption", { className: "visually-hidden" }, title),
      element("thead", {}, element("tr", {}, ...names)),
      element("tbody", {}, ...rows),
    ),
    element(
      "ul",
      { className: "legend" },
      element("li", {}, element("span", { className: "dot flagged" }), "Something flagged"),
      element("li", {}, element("span", { className: "dot quiet" }), "Nothing flagged"),
    ),
  ];
}

function cell(day, data, state, change) {
  if (monthStart(day) !== state.month) return [];
  const kind = dayState(day, data.findings, data.since_ms);
  const number = element("span", { className: day === midnight(Date.now()) ? "today" : "" }, String(new Date(day).getDate()));
  if (kind === "none") return [element("div", { className: "day blank" }, number)];
  if (kind === "quiet") {
    const text = element("span", { className: "visually-hidden" }, "Nothing flagged");
    return [element("div", { className: "day" }, number, text, element("span", { className: "dot quiet" }))];
  }
  const pick = button("", () => change({ day: state.day === day ? null : day }));
  pick.append(number, element("span", { className: "dot flagged" }));
  pick.setAttribute("aria-label", `${sentence(dayName(day))}: something flagged. Show only this day`);
  pick.setAttribute("aria-pressed", state.day === day);
  pick.dataset.day = day;
  return [pick];
}

// ── The list ─────────────────────────────────────────────────────────────

function list(data, cameras, state, change, reload) {
  const card = (found) => entry(found, cameras, reload);
  if (state.day !== null) {
    return [
      element("h2", {}, sentence(dayName(state.day))),
      ...real(data.findings).filter((f) => onDay(f, state.day)).map(card),
      element("div", { className: "actions" }, button("Show every day", () => change({ day: null }), "secondary")),
    ];
  }
  const parts = [];
  let day = null;
  for (const found of data.findings) {
    if (dayName(found.flagged_ms) !== day) {
      day = dayName(found.flagged_ms);
      parts.push(element("h2", {}, sentence(day)));
    }
    parts.push(card(found));
  }
  return parts.length ? parts : [empty()];
}

try {
  const [data, { cameras }] = await Promise.all([api("/api/history"), api("/api/cameras")]);
  const state = { month: monthStart(Date.now()), day: null };
  const change = (what) => {
    Object.assign(state, what);
    const focused = document.activeElement?.dataset?.day;
    drawCalendar();
    if (focused) $("calendar").querySelector(`[data-day="${focused}"]`)?.focus();
    if ("day" in what) swap(drawList);
  };
  const drawCalendar = () => $("calendar").replaceChildren(...calendar(data, state, change));
  const drawList = () => $("history").replaceChildren(...list(data, cameras, state, change, reload));
  const reload = async () => {
    Object.assign(data, await api("/api/history"));
    drawList();
    drawCalendar();
  };
  drawList();
  if (data.since_ms || data.findings.length) {
    drawCalendar();
    $("calendar").hidden = false;
  }
} catch (error) {
  $("history").replaceChildren();
  say(error.message);
}

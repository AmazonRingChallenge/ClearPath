// What ClearPath's pages share. Import what you need: import { api, element } from "./app.js";

export const $ = (id) => document.getElementById(id);

// ── Language (i18n.py explains how translation works) ────────────────────

const language = document.documentElement.lang;
const { words = {}, fixes = {} } =
  language === "en" ? {} : await fetch(`/static/words-${language}.json`).then((res) => res.json()).catch(() => ({}));

/** Dates the way the person's device writes them, if that is in the language of the page. */
export const locale = navigator.languages.find((name) => name.split("-")[0] === language) ?? `${language}-US`;

/** The text in the language of the page: t("Hello {name}", { name }). `text` has to be written out here, so scripts/words.py finds it. */
export function t(text, values) {
  const found = words[text] || text;
  if (!values) return found;
  const filled = found.replace(/\{(\w+)\}/g, (all, key) => values[key] ?? all);
  return Object.entries(fixes).reduce((so, [wrong, right]) => so.replaceAll(wrong, right), filled);
}

/** "Hallway, Kitchen and Porch" */
export const listed = (names) => new Intl.ListFormat(locale, { type: "conjunction" }).format(names);

const PATIENCE = 30_000; // a little longer than the server may take

/** Errors have a text for the person. `unreachable` says that no answer came, so what was sent may still have been saved. */
export async function api(path, options) {
  // Without a limit, a connection that dies quietly leaves the page waiting forever.
  const giveUp = new AbortController();
  const timer = setTimeout(() => giveUp.abort(), PATIENCE);
  let res, body;
  try {
    res = await fetch(path, { ...options, signal: giveUp.signal });
    if (res.status === 401) {
      location.reload(); // shows how to sign in
      return new Promise(() => {});
    }
    body = await res.json().catch((error) => {
      if (error.name === "AbortError" || error instanceof TypeError) throw error; // cut off half way
      return {};
    });
  } catch {
    throw Object.assign(new Error(t("ClearPath can't be reached. Check your internet connection and try again.")), { unreachable: true });
  } finally {
    clearTimeout(timer);
  }
  if (!res.ok) {
    throw new Error(typeof body.detail === "string" ? body.detail : t("Something went wrong. Please try again."));
  }
  return body;
}

export const send = (method, path, body) =>
  api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

/** Text from the server is always added as text, never as HTML. */
export function element(tag, props = {}, ...children) {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children);
  return el;
}

export function button(text, onclick, className = "") {
  return element("button", { type: "button", className, onclick }, text);
}

const SVG = "http://www.w3.org/2000/svg";

export function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG, "use");
  use.setAttribute("href", `/static/icons.svg#${name}`);
  svg.append(use);
  return svg;
}

export function tag(text, iconName, className = "") {
  return element("span", { className: `tag ${className}` }, icon(iconName), text);
}

/** Shows a message in the page's <p id="message">. `kind` is "bad" or "" (good news). */
export function say(text, kind = "bad") {
  const el = $("message");
  el.textContent = text;
  el.hidden = !text;
  el.className = `note ${kind}`;
  if (text) el.scrollIntoView({ block: "nearest" });
}

const pageBack = $("page-back");
const pageBackLabel = pageBack?.textContent;

/** For pages with several steps in one: Back at the top runs `goBack`, or leaves the page again without one. */
export function setBack(goBack = null) {
  if (!pageBack) return;
  pageBack.lastElementChild.textContent = goBack ? t("Back") : pageBackLabel;
  pageBack.onclick = goBack && ((event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey) return; // a new tab gets the page above
    event.preventDefault();
    goBack();
  });
}

/** Draws part of a page again without losing the place of someone who uses a keyboard or a screen reader. */
export function keepingFocus(root, change) {
  const at = document.activeElement;
  if (!root.contains(at)) return change();
  // The same button in the same card (data-key), since the button itself is about to be replaced.
  const name = (el) => [el.closest("[data-key]")?.dataset.key, el.tagName, el.getAttribute("aria-label") ?? el.textContent].join("|");
  const wanted = name(at);
  const key = at.closest("[data-key]")?.dataset.key;
  change();
  const all = [...root.querySelectorAll("a, button, input, select, summary")];
  const next = all.find((el) => name(el) === wanted) ?? all.find((el) => key && el.closest("[data-key]")?.dataset.key === key);
  if (next) return next.focus({ preventScroll: true });
  const title = root.querySelector("h1") ?? root;
  title.tabIndex = -1;
  title.focus({ preventScroll: true });
}

/** Changes the page with a soft fade, where the browser can. */
export function swap(change) {
  if (!document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) return change();
  // Rejected when another change follows at once, or the tab is hidden. The change itself still happens.
  document.startViewTransition(change).ready.catch(() => {});
}

// ── Dates ────────────────────────────────────────────────────────────────

const midnight = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate());

const daysAgo = (ms) => Math.round((midnight(new Date()) - midnight(new Date(ms))) / 86_400_000);

/** "Today", "Yesterday" or "Thursday, December 24" */
export function dayName(ms) {
  if (daysAgo(ms) === 0) return t("Today");
  if (daysAgo(ms) === 1) return t("Yesterday");
  return new Date(ms).toLocaleDateString(locale, { weekday: "long", month: "long", day: "numeric" });
}

export const timeOf = (ms) => new Date(ms).toLocaleTimeString(locale, { hour: "numeric", minute: "2-digit" });

/** "today at 7:14 PM", for the middle of a sentence */
export function when(ms) {
  const time = timeOf(ms);
  if (daysAgo(ms) === 0) return t("today at {time}", { time });
  if (daysAgo(ms) === 1) return t("yesterday at {time}", { time });
  return t("{day} at {time}", { day: dayName(ms), time });
}

/** "Today, 7:14 PM" or "Mon, Dec 21", for lists */
export function briefly(ms) {
  if (daysAgo(ms) < 2) return `${dayName(ms)}, ${timeOf(ms)}`;
  return new Date(ms).toLocaleDateString(locale, { weekday: "short", month: "short", day: "numeric" });
}

export function sentence(text) {
  return text[0].toUpperCase() + text.slice(1);
}

// ── Pictures ─────────────────────────────────────────────────────────────

/** kind: "picture" (kept for 7 days) or "reference" (approved) */
export const imageUrl = (kind, camera, takenMs) => `/api/${kind}?${new URLSearchParams({ camera, taken_ms: takenMs })}`;

export const svgPoints = (points) => points.map(([x, y]) => `${x * 100},${y * 100}`).join(" ");

/** A camera picture with the route and a box drawn on it, if given. `label` says what is in the box. */
export function stage({ src, alt, route = null, box = null, label = "", onerror = null }) {
  const el = element("div", { className: "stage loading" });
  const done = () => el.classList.remove("loading");
  const failed = (event) => {
    done();
    onerror?.(event);
  };
  el.append(element("img", { alt, src, draggable: false, onload: done, onerror: failed }));
  if (route) {
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 100 100");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", "true");
    const shape = document.createElementNS(SVG, "polygon");
    shape.setAttribute("points", svgPoints(route));
    svg.append(shape);
    el.append(svg);
  }
  if (box) {
    const [left, top, right, bottom] = box.map((share) => share * 100);
    const mark = element("div", { className: "box" });
    Object.assign(mark.style, { left: `${left}%`, top: `${top}%`, width: `${right - left}%`, height: `${bottom - top}%` });
    // On whichever side of the picture has the room, so a long label stays inside it.
    if (label) mark.append(element("span", { className: `name${left > 50 ? " end" : ""}${top < 25 ? " below" : ""}`, ariaHidden: "true" }, label));
    el.append(mark);
  }
  return el;
}

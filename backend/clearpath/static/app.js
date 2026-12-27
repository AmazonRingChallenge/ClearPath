// What ClearPath's pages share. Import what you need: import { api, element } from "./app.js";

export const $ = (id) => document.getElementById(id);

export async function api(path, options) {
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

/** Changes the page with a soft fade, where the browser can. */
export function swap(change) {
  if (!document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) return change();
  // Rejected when another change follows at once, or the tab is hidden. The change itself still happens.
  document.startViewTransition(change).ready.catch(() => {});
}

// ── Dates ────────────────────────────────────────────────────────────────

const midnight = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate());

/** "Today", "Yesterday" or "Thursday, December 24" */
export function dayName(ms) {
  const days = Math.round((midnight(new Date()) - midnight(new Date(ms))) / 86_400_000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return new Date(ms).toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric" });
}

export const timeOf = (ms) => new Date(ms).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });

/** "today at 7:14 PM", for the middle of a sentence */
export function when(ms) {
  const day = dayName(ms);
  return `${day === "Today" || day === "Yesterday" ? day.toLowerCase() : day} at ${timeOf(ms)}`;
}

export function sentence(text) {
  return text[0].toUpperCase() + text.slice(1);
}

// ── Pictures ─────────────────────────────────────────────────────────────

/** kind: "picture" (kept for 7 days) or "reference" (approved) */
export const imageUrl = (kind, camera, takenMs) => `/api/${kind}?${new URLSearchParams({ camera, taken_ms: takenMs })}`;

export const svgPoints = (points) => points.map(([x, y]) => `${x * 100},${y * 100}`).join(" ");

/** A camera picture with the route and a yellow box drawn on it, if given. */
export function stage({ src, alt, route = null, box = null, onerror = null }) {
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
    el.append(mark);
  }
  return el;
}

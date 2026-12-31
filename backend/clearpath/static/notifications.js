// Turning notifications on for this device, and choosing what to hear about.
// The resident and the people they invited share this page; only the addresses differ.
import { $, api, button, element, locale, say, send, t } from "./app.js";
import { showOnly } from "./sections.js";

const family = location.pathname.startsWith("/shared/");
const API = `/api${family ? "/shared" : ""}/notifications`;
const home = family ? location.search : ""; // which home, for someone who helps in several
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone ?? "";
const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const installed = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
// An iPad says it's a Mac, but no Mac has a touchscreen.
const apple = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

let state = null; // what the API returned
let subscription = null; // this browser's own

const bytes = (text) => Uint8Array.from(atob(text.replaceAll("-", "+").replaceAll("_", "/")), (c) => c.charCodeAt(0));

async function idOf(endpoint) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 32);
}

function register() {
  const { endpoint, keys } = subscription.toJSON();
  return send("PUT", `${API}/device${home}`, { endpoint, ...keys, zone });
}

/** Runs one change, shows the page again, then says how it went. */
async function save(change, done) {
  say("");
  try {
    const result = await change();
    if (result?.key !== undefined) state = result;
    await show();
    if (done) say(done, "");
  } catch (error) {
    await show();
    say(error.message);
  }
}

async function turnOn() {
  // Ask first: browsers only show the question right after a press.
  if ((await Notification.requestPermission()) !== "granted") return;
  const worker = await navigator.serviceWorker.register("/sw.js");
  await navigator.serviceWorker.ready;
  const key = bytes(state.key);
  try {
    subscription = await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
  } catch {
    // A sign-up made with an older key is in the way.
    await (await worker.pushManager.getSubscription())?.unsubscribe();
    try {
      subscription = await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    } catch {
      throw new Error(t("This browser couldn't turn notifications on. Check your internet connection, or try another browser."));
    }
  }
  return register();
}

async function turnOff() {
  // Only here, not subscription.unsubscribe(): this browser may also be used for another home.
  return send("DELETE", `${API}/device${home}`, { endpoint: subscription.endpoint });
}

async function deviceCard() {
  const text = (words) => element("p", {}, words);
  if (!state.key) return [text(t("Notifications aren't set up for ClearPath yet."))];
  if (apple && !installed) {
    return [
      text(t("On an iPhone or iPad, notifications only work when ClearPath is on your Home Screen.")),
      element("div", { className: "actions" }, element("a", { className: "button", href: "/install" }, t("Add it to your Home Screen"))),
      element("p", { className: "hint" }, t("Then open ClearPath from there and come back to this page. If it asks you to sign in, get a code with \"Use another device\" below.")),
    ];
  }
  if (!supported) return [text(t("This browser can't show notifications. Try Chrome, Edge, Firefox or Safari."))];
  if (Notification.permission === "denied") {
    return [text(t("Notifications from ClearPath are blocked on this device. Allow them in your phone's or browser's settings, then open this page again."))];
  }
  const on = subscription && Notification.permission === "granted" && state.devices.includes(await idOf(subscription.endpoint));
  if (!on) {
    return [
      text(t("Get a notification here, even when ClearPath isn't open. It never contains a picture.")),
      element("div", { className: "actions" }, button(t("Turn on notifications"), () => save(turnOn))),
    ];
  }
  return [
    text(t("Notifications are on for this device.")),
    element(
      "div",
      { className: "actions" },
      button(t("Send a test"), () => save(() => send("POST", `${API}/test${home}`, { endpoint: subscription.endpoint }), t("Sent. It should arrive in a few seconds."))),
      button(t("Turn off"), () => save(turnOff, t("Notifications are off for this device.")), "secondary"),
    ),
  ];
}

const clock = (minutes) => new Date(2000, 0, 1, 0, minutes).toLocaleTimeString(locale, { hour: "numeric", minute: "2-digit" });

function showChoices() {
  const reachable = state.devices.length > 0;
  for (const name of ["alerts", "nights", "moved", "bedtime", "weekly"]) $(name).checked = state[name];
  // Leave a choice that's already on, so it can always be turned off.
  $("alerts").disabled = !reachable && !state.alerts;
  $("nights-field").hidden = !state.alerts;
  $("moved-field").hidden = state.moved === null; // family can't update the route
  $("moved").disabled = !reachable;
  $("bedtime").disabled = !reachable && !state.bedtime;
  $("weekly").disabled = !reachable && !state.email && !state.weekly;
  $("bedtime-at").replaceChildren(...state.bedtimes.map((m) => element("option", { value: m, selected: m === state.bedtime_at }, clock(m))));
  $("time-field").hidden = !state.bedtime;
  let how = t("Turn on notifications first, or confirm your email address for alerts.");
  if (state.email) how = t("Sunday evening, by email to {email}.", state);
  else if (reachable) how = t("Sunday evening, as a notification.");
  $("weekly-hint").textContent = `${t("What was flagged, how quickly it was cleared, and who helped.")} ${how}`;
}

const choose = () =>
  save(
    () =>
      send("PUT", API + home, {
        alerts: $("alerts").checked,
        nights: $("nights").checked,
        bedtime: $("bedtime").checked,
        bedtime_at: Number($("bedtime-at").value),
        weekly: $("weekly").checked,
        ...(family ? {} : { moved: $("moved").checked }),
        zone,
      }),
    t("Saved."),
  );

const TURNS = { 0: t("Everyone at once"), 2: t("One at a time, 2 hours apart"), 4: t("One at a time, 4 hours apart"), 8: t("One at a time, 8 hours apart") };

function showTurns() {
  const { turns } = state;
  $("turns-part").hidden = !turns || turns.people.length < 2;
  if ($("turns-part").hidden) return;
  const ids = turns.people.map((p) => p.id);
  const put = (hours, order) => save(() => send("PUT", `${API}/turns`, { hours, order, zone }), t("Saved."));
  $("turn-hours").replaceChildren(
    ...Object.entries(TURNS).map(([hours, label]) =>
      element(
        "label",
        { className: "choice" },
        element("input", { type: "radio", name: "hours", value: hours, checked: Number(hours) === turns.hours, onchange: () => put(Number(hours), ids) }),
        element("span", {}, label),
      ),
    ),
  );
  $("order-part").hidden = !turns.hours;
  $("order").replaceChildren(
    ...turns.people.map((person, i) => {
      const row = element("li", { className: "row" }, element("span", {}, element("strong", {}, person.name), person.hears ? t("Alerts are on") : t("Hasn't turned on alerts, so is skipped")));
      if (i) {
        const up = button(t("Move up"), () => put(turns.hours, [...ids.slice(0, i - 1), person.id, ids[i - 1], ...ids.slice(i + 1)]), "secondary");
        up.setAttribute("aria-label", t("Move {name} up", person));
        row.append(up);
      }
      return row;
    }),
  );
}

async function show() {
  $("device").replaceChildren(...(await deviceCard()));
  showChoices();
  showTurns();
}

async function start() {
  state = await api(API + home);
  if (supported) subscription = (await (await navigator.serviceWorker.getRegistration("/"))?.pushManager.getSubscription()) ?? null;
  if (subscription && state.devices.includes(await idOf(subscription.endpoint))) {
    state = await register(); // keeps its sign-in and time zone current
  }
  await show();
  showOnly("home");
}

$("see-week").firstElementChild.href += home;
for (const id of ["alerts", "nights", "moved", "bedtime", "weekly", "bedtime-at"]) $(id).onchange = choose;
$("choices").onsubmit = $("turns").onsubmit = (event) => event.preventDefault();
start().catch((error) => {
  $("loading").hidden = true;
  say(error.message);
});

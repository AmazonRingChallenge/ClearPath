// What an invited person sees: possible obstructions, and who is taking care of each.
// Someone who helps in several homes starts with a list of them.
import { $, api, button, element, icon, say, send, sentence, stage, when } from "./app.js";
import { showOnly } from "./sections.js";
import { obstruction, taskTag, taskText } from "./tasks.js";

let homes = []; // what /api/shared returned
let home = null; // the one that is open

/** An address for the home that is open. */
const at = (path, params = {}) => `${path}?${new URLSearchParams({ home: home.id, ...params })}`;

const act = (finding, action, done) => async () => {
  say("");
  let problem = "";
  try {
    await send("POST", at("/api/shared/tasks"), { finding: finding.id, action });
  } catch (error) {
    problem = error.message;
  }
  try {
    await refresh(); // also after a problem, because it means something changed
    say(problem || done, !problem);
  } catch (error) {
    say(error.message);
  }
};

function findingCard(finding) {
  const { task } = finding;
  const card = element("section", { className: "card" }, taskTag(task));
  if (home.pictures) {
    const picture = stage({
      src: at("/api/shared/picture", { finding: finding.id }),
      alt: "Newest picture of the walking route, with a yellow box around the possible obstruction",
      box: finding.box,
      onerror: () => picture.replaceWith(element("p", { className: "hint" }, "The picture is no longer available.")),
    });
    card.append(picture);
  }
  const actions = element("div", { className: "actions" });
  if (task.state === "open") actions.append(button("I'll take care of it", act(finding, "handle", "Thank you. Others can see you're on it.")));
  if (task.state !== "resolved") {
    actions.append(button("It's been moved", act(finding, "resolve", "Thank you. ClearPath will check the next picture."), task.state === "open" ? "secondary" : ""));
  }
  if (task.state === "handling" && task.yours) actions.append(button("I can't after all", act(finding, "release", "No problem. Others can take care of it."), "secondary"));
  card.append(
    element("h2", {}, obstruction(finding)),
    ...(finding.where ? [element("h3", {}, finding.where)] : []),
    element("p", {}, `${finding.phrase ? `It looks like ${finding.phrase}. It` : "Something"} has been in this spot since ${when(finding.first_ms)}. Last seen ${when(finding.seen_ms)}.`),
    element("p", { className: "note" }, taskText(task)),
    ...(actions.childElementCount ? [actions] : []),
  );
  return card;
}

const FREQUENCIES = { 1: "At most one email a day", 7: "At most one email a week" };

/** Off until this person turns it on, and until they confirm the address from an email. */
function alertCard({ email, every_days, confirmed }) {
  const save = (body, done) => async () => {
    say("");
    try {
      const { alerts } = await send("PUT", at("/api/shared/alerts"), body());
      await refresh();
      say(alerts.every_days && alerts.confirmed ? "Email alerts are on." : done, "");
    } catch (error) {
      say(error.message);
    }
  };
  const off = (label) => button(label, save(() => ({ every_days: 0 }), "Email alerts are off."), "secondary");
  if (every_days && confirmed) {
    return [element("p", {}, `Alerts go to ${email}. ${FREQUENCIES[every_days]}.`), element("div", { className: "actions" }, off("Turn off"))];
  }
  const address = element("input", { type: "email", value: email || homes.find((h) => h.alerts?.confirmed)?.alerts.email || "", required: true, maxLength: 254, autocomplete: "email" });
  const waiting = Boolean(every_days);
  const choices = Object.entries(FREQUENCIES).map(([days, label]) =>
    element("label", { className: "choice" }, element("input", { type: "radio", name: "days", value: days, checked: Number(days) === (every_days || 1) }), element("span", {}, label)),
  );
  const form = element(
    "form",
    {},
    element("p", {}, waiting ? `Check your inbox: we sent an email to ${email}. Press Confirm in it to turn alerts on.` : "Get an email when something may be in the way. It never contains a picture."),
    element("label", { className: "field" }, "Your email address", address),
    element("fieldset", {}, element("legend", {}, "How often"), ...choices),
    element("div", { className: "actions" }, element("button", {}, waiting ? "Send it again" : "Turn on"), ...(waiting ? [off("Never mind")] : [])),
  );
  form.onsubmit = (event) => {
    event.preventDefault();
    const every = Number(new FormData(form).get("days"));
    save(() => ({ every_days: every, email: address.value }), "Almost done. Check your inbox and press Confirm.")();
  };
  return [form];
}

const needsLook = ({ findings }) => findings.filter((f) => f.task.state === "open").length;

/** What matters about a home in a few words. */
function summary(one) {
  const open = needsLook(one);
  const others = one.findings.length - open;
  if (open) return `${open === 1 ? "1 spot needs" : `${open} spots need`} a look${others ? `, ${others} being taken care of` : ""}`;
  if (others) return `${others === 1 ? "1 spot is" : `${others} spots are`} being taken care of`;
  return "Nothing flagged right now";
}

function homeRow(one) {
  const open = needsLook(one);
  return element(
    "li",
    {},
    element(
      "button",
      { type: "button", className: open ? "row warn" : "row", onclick: () => openHome(one.id) },
      icon(open ? "alert" : one.findings.length ? "family" : "home"),
      element("span", {}, element("strong", {}, one.home_name), summary(one)),
      icon("next"),
    ),
  );
}

function showHomes() {
  home = null;
  history.replaceState(null, "", "/shared");
  const waiting = homes.filter(needsLook).length;
  $("homes-title").textContent = waiting
    ? `${waiting} of ${homes.length} homes ${waiting === 1 ? "needs" : "need"} a look`
    : "Nothing needs a look right now";
  $("homes-list").replaceChildren(...homes.map(homeRow));
  showOnly("homes");
}

function openHome(id) {
  home = homes.find((one) => one.id === id) ?? null;
  if (home) showOne();
  else showHomes();
}

/** Loads everything again and stays where the person was. */
async function refresh() {
  const id = home?.id ?? location.hash.slice(1);
  ({ homes } = await api("/api/shared"));
  if (homes.length === 1) openHome(homes[0].id);
  else openHome(id);
}

function showOne() {
  const several = homes.length > 1;
  history.replaceState(null, "", several ? `#${home.id}` : "/shared");
  $("all-homes").hidden = !several;
  $("title").textContent = several ? `${home.home_name}'s home` : `Hello ${home.name}`;
  $("whose").textContent = home.findings.length
    ? `Something may be in the way in ${home.home_name}'s home.`
    : `You're helping keep the walking routes in ${home.home_name}'s home clear.`;
  $("findings").replaceChildren(...home.findings.map(findingCard));
  $("nothing").hidden = home.findings.length > 0;
  $("cleared-part").hidden = !home.cleared.length;
  $("cleared").replaceChildren(
    ...home.cleared.map((c) => element(
        "li",
        { className: "row" },
        icon("check"),
        element("span", {}, element("strong", {}, sentence(when(c.ended_ms))), `${c.where ? `${c.where}. ` : ""}Something had been there since ${when(c.first_ms)}.`),
      )),
  );
  $("alerts-part").hidden = !home.alerts;
  if (home.alerts) $("alerts").replaceChildren(...alertCard(home.alerts));
  $("phone-link").href = at("/shared/notifications");
  $("sign-out-text").textContent = several
    ? "This signs you out of every home you help with. To sign in again you'll need a code from another device where you're signed in, or a new link for each home."
    : "To sign in again you'll need a code from another device where you're signed in, or a new link.";
  $("leave-text").textContent = `You'll no longer see anything of ${home.home_name}'s home, and your name and email address are deleted. Only ${home.home_name} can invite you again.`;
  showOnly("home");
}

const checkAgain = () => refresh().catch((error) => say(error.message));
$("check-again").onclick = $("check-homes").onclick = checkAgain;
$("all-homes").onclick = showHomes;
$("leave").onclick = async () => {
  try {
    await send("POST", at("/api/shared/leave"), {});
    history.replaceState(null, "", "/shared");
    location.reload();
  } catch (error) {
    say(error.message);
  }
};
refresh().catch((error) => {
  $("loading").hidden = true;
  say(error.message);
});

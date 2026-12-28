// What an invited person sees: possible obstructions, and who is taking care of each.
// Someone who helps in several homes starts with a list of them.
import { $, api, button, element, icon, say, send, sentence, stage, t, when } from "./app.js";
import { showOnly } from "./sections.js";
import { obstruction, taskTag, taskText, thing } from "./tasks.js";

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
  const card = element("section", { className: "card view" });
  if (home.pictures) {
    const picture = stage({
      src: at("/api/shared/picture", { finding: finding.id }),
      alt: t("Newest picture of the walking route, with a box around the possible obstruction"),
      box: finding.box,
      label: thing(finding),
      onerror: () => picture.replaceWith(element("p", { className: "hint gone" }, t("The picture is no longer available."))),
    });
    card.append(picture);
  }
  const actions = element("div", { className: "actions" });
  if (task.state === "open") actions.append(button(t("I'll take care of it"), act(finding, "handle", t("Thank you. Others can see you're on it."))));
  if (task.state !== "resolved") {
    actions.append(button(t("It's been moved"), act(finding, "resolve", t("Thank you. ClearPath will check the next picture.")), task.state === "open" ? "secondary" : ""));
  }
  if (task.state === "handling" && task.yours) actions.append(button(t("I can't after all"), act(finding, "release", t("No problem. Others can take care of it.")), "secondary"));
  const times = { since: when(finding.first_ms), seen: when(finding.seen_ms) };
  const body = element("div", { className: "body" });
  body.append(
    taskTag(task),
    element("h2", {}, obstruction(finding)),
    ...(finding.where ? [element("h3", {}, finding.where)] : []),
    element(
      "p",
      {},
      finding.looks_like
        ? `${finding.looks_like} ${t("Here since {since}. Last seen {seen}.", times)}`
        : t("Something has been in this spot since {since}. Last seen {seen}.", times),
    ),
    element("p", { className: "note" }, taskText(task)),
    ...(actions.childElementCount ? [actions] : []),
  );
  card.append(body);
  return card;
}

const FREQUENCIES = { 1: t("At most one email a day"), 7: t("At most one email a week") };

/** Off until this person turns it on, and until they confirm the address from an email. */
function alertCard({ email, every_days, confirmed }) {
  const save = (body, done) => async () => {
    say("");
    try {
      const { alerts } = await send("PUT", at("/api/shared/alerts"), body());
      await refresh();
      say(alerts.every_days && alerts.confirmed ? t("Email alerts are on.") : done, "");
    } catch (error) {
      say(error.message);
    }
  };
  const off = (label) => button(label, save(() => ({ every_days: 0 }), t("Email alerts are off.")), "secondary");
  if (every_days && confirmed) {
    return [element("p", {}, `${t("Alerts go to {email}.", { email })} ${FREQUENCIES[every_days]}.`), element("div", { className: "actions" }, off(t("Turn off")))];
  }
  const address = element("input", { type: "email", value: email || homes.find((h) => h.alerts?.confirmed)?.alerts.email || "", required: true, maxLength: 254, autocomplete: "email" });
  const waiting = Boolean(every_days);
  const choices = Object.entries(FREQUENCIES).map(([days, label]) =>
    element("label", { className: "choice" }, element("input", { type: "radio", name: "days", value: days, checked: Number(days) === (every_days || 1) }), element("span", {}, label)),
  );
  const form = element(
    "form",
    {},
    element("p", {}, waiting ? t("Check your inbox: we sent an email to {email}. Press Confirm in it to turn alerts on.", { email }) : t("Get an email when something may be in the way. It never contains a picture.")),
    element("label", { className: "field" }, t("Your email address"), address),
    element("fieldset", {}, element("legend", {}, t("How often")), ...choices),
    element("div", { className: "actions" }, element("button", {}, waiting ? t("Send it again") : t("Turn on")), ...(waiting ? [off(t("Never mind"))] : [])),
  );
  form.onsubmit = (event) => {
    event.preventDefault();
    const every = Number(new FormData(form).get("days"));
    save(() => ({ every_days: every, email: address.value }), t("Almost done. Check your inbox and press Confirm."))();
  };
  return [form];
}

const needsLook = ({ findings }) => findings.filter((f) => f.task.state === "open").length;

/** What matters about a home in a few words. */
function summary(one) {
  const open = needsLook(one);
  const others = one.findings.length - open;
  const parts = [];
  if (open) parts.push(open === 1 ? t("1 spot needs a look") : t("{count} spots need a look", { count: open }));
  if (others) parts.push(others === 1 ? t("1 spot is being taken care of") : t("{count} spots are being taken care of", { count: others }));
  if (parts.length) return parts.join(", ");
  return t("Nothing flagged right now");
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
    ? waiting === 1
      ? t("1 of {all} homes needs a look", { all: homes.length })
      : t("{count} of {all} homes need a look", { count: waiting, all: homes.length })
    : t("Nothing needs a look right now");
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
  $("title").textContent = several ? t("{home}'s home", { home: home.home_name }) : t("Hello {name}", home);
  $("whose").textContent = home.findings.length
    ? t("Something may be in the way in {home}'s home.", { home: home.home_name })
    : t("You're helping keep the walking routes in {home}'s home clear.", { home: home.home_name });
  $("top").className = `headline ${home.findings.length ? "attention" : "clear"}`;
  $("sign").replaceChildren(icon(home.findings.length ? "alert" : "check"));
  $("findings").replaceChildren(...home.findings.map(findingCard));
  $("nothing").hidden = home.findings.length > 0;
  $("cleared-part").hidden = !home.cleared.length;
  $("cleared").replaceChildren(
    ...home.cleared.map((c) => element(
        "li",
        { className: "row" },
        icon("check"),
        element("span", {}, element("strong", {}, sentence(when(c.ended_ms))), `${c.where ? `${c.where}. ` : ""}${t("Something had been there since {when}.", { when: when(c.first_ms) })}`),
      )),
  );
  $("alerts-part").hidden = !home.alerts;
  if (home.alerts) $("alerts").replaceChildren(...alertCard(home.alerts));
  $("phone-link").href = at("/shared/notifications");
  $("sign-out-text").textContent = several
    ? t("This signs you out of every home you help with. To sign in again you'll need a code from another device where you're signed in, or a new link for each home.")
    : t("To sign in again you'll need a code from another device where you're signed in, or a new link.");
  $("leave-text").textContent = t("You'll no longer see anything of {home}'s home, and your name and email address are deleted. Only {home} can invite you again.", { home: home.home_name });
  showOnly("home", several ? showHomes : null);
}

const checkAgain = () => refresh().catch((error) => say(error.message));
$("check-again").onclick = $("check-homes").onclick = checkAgain;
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

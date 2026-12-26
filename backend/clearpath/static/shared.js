// What an invited person sees: possible obstructions, and who is taking care of each.
import { $, api, button, element, icon, say, send, sentence, stage, when } from "./app.js";
import { showOnly } from "./sections.js";
import { taskTag, taskText } from "./tasks.js";

let home = null; // what /api/shared returned

const act = (finding, action, done) => async () => {
  say("");
  let problem = "";
  try {
    await send("POST", "/api/shared/tasks", { finding: finding.id, action });
  } catch (error) {
    problem = error.message;
  }
  try {
    await showHome(); // also after a problem, because it means something changed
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
      src: `/api/shared/picture?${new URLSearchParams({ finding: finding.id })}`,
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
    element("h2", {}, "Possible obstruction"),
    element("p", {}, `Something has been in this spot since ${when(finding.first_ms)}. Last seen ${when(finding.seen_ms)}.`),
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
      await send("PUT", "/api/shared/alerts", body());
      await showHome();
      say(done, "");
    } catch (error) {
      say(error.message);
    }
  };
  const off = (label) => button(label, save(() => ({ every_days: 0 }), "Email alerts are off."), "secondary");
  if (every_days && confirmed) {
    return [element("p", {}, `Alerts go to ${email}. ${FREQUENCIES[every_days]}.`), element("div", { className: "actions" }, off("Turn off"))];
  }
  const address = element("input", { type: "email", value: email, required: true, maxLength: 254, autocomplete: "email" });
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

async function showHome() {
  home = await api("/api/shared");
  $("title").textContent = `Hello ${home.name}`;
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
        element("span", {}, element("strong", {}, sentence(when(c.ended_ms))), `Something had been there since ${when(c.first_ms)}.`),
      )),
  );
  $("alerts-part").hidden = !home.alerts;
  if (home.alerts) $("alerts").replaceChildren(...alertCard(home.alerts));
  $("leave-text").textContent = `You'll no longer see anything of ${home.home_name}'s home, and your name and email address are deleted. Only ${home.home_name} can invite you again.`;
  showOnly("home");
}

$("check-again").onclick = () => showHome().catch((error) => say(error.message));
$("leave").onclick = async () => {
  try {
    await send("POST", "/api/shared/leave", {});
    location.reload();
  } catch (error) {
    say(error.message);
  }
};
showHome().catch((error) => {
  $("loading").hidden = true;
  say(error.message);
});

// The resident's page for family access: invite people, choose what they see, remove them.
import { $, api, button, element, say, send, tag } from "./app.js";
import { showOnly } from "./sections.js";

let family = null; // what /api/family returned

const memberPath = (member) => `/api/family/${member.id}`;
const day = (seconds) => new Date(seconds * 1000).toLocaleDateString(undefined, { month: "long", day: "numeric" });
const cameraLabel = (id) => family.cameras.find((c) => c.id === id).name;

async function load() {
  family = await api("/api/family");
}

// ── What someone may see ─────────────────────────────────────────────────

/** Camera ticks (only when there is a choice) and the pictures choice. `read` returns what was chosen. */
function accessFields(member) {
  const cameras = family.cameras.map(({ id }) => {
    const input = element("input", { type: "checkbox", checked: member ? member.cameras.includes(id) : false });
    return { id, input };
  });
  const single = family.cameras.length === 1;
  const choices = [
    [true, "With pictures", "They see the newest picture of each possible obstruction. Anyone in view at that moment is in the picture too."],
    [false, "Without pictures", "They only see that something may be in the way, what it looks like (\"a laundry basket\"), and since when."],
  ].map(([value, title, hint]) => {
    const input = element("input", { type: "radio", name: "pictures", required: true, checked: member ? member.pictures === value : false });
    const text = element("span", {}, element("strong", {}, title), element("span", { className: "hint" }, hint));
    return { value, input, label: element("label", { className: "choice" }, input, text) };
  });
  const parts = [];
  if (!single) {
    parts.push(
      element(
        "fieldset",
        {},
        element("legend", {}, "Which cameras?"),
        ...cameras.map(({ id, input }) => element("label", { className: "choice" }, input, element("span", {}, cameraLabel(id)))),
      ),
    );
  }
  parts.push(element("fieldset", {}, element("legend", {}, "What can they see?"), ...choices.map((c) => c.label)));
  const read = () => ({
    cameras: single ? [family.cameras[0].id] : cameras.filter((c) => c.input.checked).map((c) => c.id),
    pictures: choices.find((c) => c.input.checked)?.value,
  });
  return { parts, read };
}

// ── The list ─────────────────────────────────────────────────────────────

function statusOf(member) {
  if (member.joined_at) return `Joined ${day(member.joined_at)}`;
  if (member.invite_expires) return `Invited. The link works until ${day(member.invite_expires)}.`;
  return "The invitation has run out. Make a new link.";
}

function seesOf(member) {
  const cameras = member.cameras.filter((id) => family.cameras.some((c) => c.id === id));
  if (!cameras.length) return "Sees nothing right now. Press Change to share a camera.";
  const where = family.cameras.length > 1 ? ` on ${cameras.map(cameraLabel).join(" and ")}` : "";
  return `Sees possible obstructions${where}, ${member.pictures ? "with" : "without"} pictures.`;
}

function memberCard(member) {
  const card = element("section", { className: "card" });
  const normal = () =>
    card.replaceChildren(
      member.joined_at ? tag("Has access", "check") : tag("Not joined yet", "history", "attention"),
      element("h2", { className: "name" }, member.name),
      element("p", {}, seesOf(member)),
      element("p", { className: "hint" }, statusOf(member)),
      element(
        "div",
        { className: "actions" },
        button("Change", change, "secondary"),
        button(member.joined_at ? "Link for another device" : "New link", newLink, "secondary"),
        button("Remove", askRemove, "link"),
      ),
    );

  const attempt = async (work) => {
    say("");
    try {
      await work();
    } catch (error) {
      say(error.message);
    }
  };

  const newLink = () =>
    attempt(async () => {
      const made = await send("POST", `${memberPath(member)}/link`, { send_email: Boolean(member.email) && family.email_ready });
      showLink(made);
    });

  function change() {
    const { parts, read } = accessFields(member);
    const form = element(
      "form",
      {},
      element("h2", {}, `Change for ${member.name}`),
      ...parts,
      element("div", { className: "actions" }, element("button", {}, "Save"), button("Cancel", normal, "secondary")),
    );
    form.onsubmit = (event) => {
      event.preventDefault();
      attempt(async () => {
        member = (await send("PATCH", memberPath(member), read())).member;
        normal();
        say(`Saved. This is what ${member.name} can see from now on.`, "");
      });
    };
    card.replaceChildren(form);
    form.querySelector("input").focus();
  }

  function askRemove() {
    const yes = button(`Remove ${member.name}`, () =>
      attempt(async () => {
        await api(memberPath(member), { method: "DELETE" });
        await showList();
        say(`${member.name} no longer has access.`, "");
      }), "danger");
    card.replaceChildren(
      element("h2", {}, `Remove ${member.name}?`),
      element("p", {}, "They're signed out straight away and can't see anything of your home. You can invite them again later."),
      element("div", { className: "actions" }, yes, button("Keep", normal, "secondary")),
    );
    yes.focus();
  }

  normal();
  return card;
}

async function showList() {
  await load();
  $("people").replaceChildren(...family.members.map(memberCard));
  $("nobody").hidden = family.members.length > 0 || !family.cameras.length;
  $("no-route").hidden = family.cameras.length > 0;
  $("invite").hidden = !family.cameras.length || family.full;
  $("full").hidden = !family.full;
  showOnly("list");
}

// ── Inviting ─────────────────────────────────────────────────────────────

function showInvite() {
  const { parts, read } = accessFields(null);
  $("access").replaceChildren(...parts);
  $("invite-form").reset();
  $("home-name").value = family.home_name;
  $("email-field").hidden = !family.email_ready;
  $("invite-form").onsubmit = async (event) => {
    event.preventDefault();
    say("");
    $("send").disabled = true;
    try {
      const made = await send("POST", "/api/family", {
        name: $("name").value,
        home_name: $("home-name").value,
        email: $("email").value,
        ...read(),
      });
      showLink(made);
    } catch (error) {
      say(error.message);
    } finally {
      $("send").disabled = false;
    }
  };
  showOnly("form");
}

function showLink({ member, token, emailed }) {
  const link = `${location.origin}/join#${token}`;
  $("link-title").textContent = emailed ? `Invitation sent to ${member.name}` : `Send this link to ${member.name}`;
  $("link-text").textContent = emailed
    ? `We emailed it to ${member.email}. You can also send the link yourself:`
    : "Send it in a message or an email. It opens what you chose to share.";
  $("link-warning").textContent = `Whoever opens the link first gets in, so send it only to ${member.name}. It works once, until ${day(member.invite_expires)}.`;
  $("link").value = link;
  $("copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText(link);
      say("Link copied.", "");
    } catch {
      $("link").select();
      say("Press and hold the link to copy it.");
    }
  };
  $("share").hidden = !navigator.share;
  $("share").onclick = () =>
    navigator.share({ title: "ClearPath", text: `${family.home_name || "I"} invited you to ClearPath`, url: link }).catch(() => {});
  showOnly("sent");
}

const back = () => showList().catch((error) => say(error.message));
$("invite").onclick = showInvite;
$("cancel").onclick = back;
$("done").onclick = back;
$("link").onfocus = () => $("link").select();
showList().catch((error) => {
  $("loading").hidden = true;
  say(error.message);
});

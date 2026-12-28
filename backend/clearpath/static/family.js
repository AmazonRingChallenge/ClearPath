// The resident's page for family access: invite people, choose what they see, remove them.
import { $, api, button, element, listed, locale, say, send, t, tag } from "./app.js";
import { showOnly } from "./sections.js";

let family = null; // what /api/family returned

const memberPath = (member) => `/api/family/${member.id}`;
const day = (seconds) => new Date(seconds * 1000).toLocaleDateString(locale, { month: "long", day: "numeric" });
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
    [true, t("With pictures"), t("They see the newest picture of each possible obstruction. Anyone in view at that moment is in the picture too.")],
    [false, t("Without pictures"), t("They only see that something may be in the way, what it looks like (\"a laundry basket\"), and since when.")],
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
        element("legend", {}, t("Which cameras?")),
        ...cameras.map(({ id, input }) => element("label", { className: "choice" }, input, element("span", {}, cameraLabel(id)))),
      ),
    );
  }
  parts.push(element("fieldset", {}, element("legend", {}, t("What can they see?")), ...choices.map((c) => c.label)));
  const read = () => ({
    cameras: single ? [family.cameras[0].id] : cameras.filter((c) => c.input.checked).map((c) => c.id),
    pictures: choices.find((c) => c.input.checked)?.value,
  });
  return { parts, read };
}

// ── The list ─────────────────────────────────────────────────────────────

function statusOf(member) {
  if (member.joined_at) {
    const joined = t("Joined {date}", { date: day(member.joined_at) });
    return member.seen_at ? `${joined}. ${t("Last opened ClearPath {date}", { date: day(member.seen_at) })}` : joined;
  }
  if (member.invite_expires) return t("Invited. The link works until {date}.", { date: day(member.invite_expires) });
  return t("The invitation has run out. Make a new link.");
}

function seesOf(member) {
  const cameras = member.cameras.filter((id) => family.cameras.some((c) => c.id === id));
  if (!cameras.length) return t("Sees nothing right now. Press Change to share a camera.");
  if (family.cameras.length > 1) {
    const where = { cameras: listed(cameras.map(cameraLabel)) };
    return member.pictures
      ? t("Sees possible obstructions on {cameras}, with pictures.", where)
      : t("Sees possible obstructions on {cameras}, without pictures.", where);
  }
  return member.pictures ? t("Sees possible obstructions, with pictures.") : t("Sees possible obstructions, without pictures.");
}

function memberCard(member) {
  const card = element("section", { className: "card" });
  const normal = () =>
    card.replaceChildren(
      member.joined_at ? tag(t("Has access"), "check") : tag(t("Not joined yet"), "history", "attention"),
      element("h2", { className: "name" }, member.name),
      element("p", {}, seesOf(member)),
      element("p", { className: "hint" }, statusOf(member)),
      element(
        "div",
        { className: "actions" },
        button(t("Change"), change, "secondary"),
        button(member.joined_at ? t("Link for another device") : t("New link"), newLink, "secondary"),
        button(t("Remove"), askRemove, "link"),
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
      element("h2", {}, t("Change for {name}", member)),
      ...parts,
      element("div", { className: "actions" }, element("button", {}, t("Save")), button(t("Cancel"), normal, "secondary")),
    );
    form.onsubmit = (event) => {
      event.preventDefault();
      attempt(async () => {
        member = (await send("PATCH", memberPath(member), read())).member;
        normal();
        say(t("Saved. This is what {name} can see from now on.", member), "");
      });
    };
    card.replaceChildren(form);
    form.querySelector("input").focus();
  }

  function askRemove() {
    const yes = button(t("Remove {name}", member), () =>
      attempt(async () => {
        await api(memberPath(member), { method: "DELETE" });
        await showList();
        say(t("{name} no longer has access.", member), "");
      }), "danger");
    card.replaceChildren(
      element("h2", {}, t("Remove {name}?", member)),
      element("p", {}, t("They're signed out straight away and can't see anything of your home. You can invite them again later.")),
      element("div", { className: "actions" }, yes, button(t("Keep"), normal, "secondary")),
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
  showOnly("form", back);
}

function showLink({ member, token, emailed }) {
  const link = `${location.origin}/join#${token}`;
  $("link-title").textContent = emailed ? t("Invitation sent to {name}", member) : t("Send this link to {name}", member);
  $("link-text").textContent = emailed
    ? t("We emailed it to {email}. You can also send the link yourself:", member)
    : t("Send it in a message or an email. It opens what you chose to share.");
  $("link-warning").textContent = t("Whoever opens the link first gets in, so send it only to {name}. It works once, until {date}.", {
    name: member.name,
    date: day(member.invite_expires),
  });
  $("link").value = link;
  $("copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText(link);
      say(t("Link copied."), "");
    } catch {
      $("link").select();
      say(t("Press and hold the link to copy it."));
    }
  };
  $("share").hidden = !navigator.share;
  const text = family.home_name ? t("{home} invited you to ClearPath", { home: family.home_name }) : t("You're invited to ClearPath");
  $("share").onclick = () => navigator.share({ title: "ClearPath", text, url: link }).catch(() => {});
  showOnly("sent", back);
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

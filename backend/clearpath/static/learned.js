// What the resident told ClearPath, with a way to take each thing back.
import { $, api, button, element, say, send, sentence, t, when } from "./app.js";

const TITLES = {
  nothing: () => t("Nothing was there"),
  belongs: ({ name }) => (name ? t("{Name}: belongs there", { Name: sentence(t(name)) }) : t("Something that belongs there")),
  name: ({ name }) => (name ? t("Really called: {name}", { name: t(name) }) : t("Had the wrong name")),
};
const EFFECTS = {
  nothing: t("ClearPath stays quiet about this spot while it looks the same."),
  belongs: t("ClearPath stays quiet about this spot while it looks the same."),
  name: t("ClearPath uses this for things that look the same."),
};

function card(lesson) {
  const title = TITLES[lesson.kind](lesson);
  const forget = button(t("Forget this"), async () => {
    forget.disabled = true;
    try {
      await send("POST", "/api/learned/forget", { id: lesson.id });
      await show();
      say(t("Forgotten. If it's still there, ClearPath will point it out again after the next pictures."), "");
    } catch (error) {
      say(error.message);
      forget.disabled = false;
    }
  }, "secondary");
  forget.setAttribute("aria-label", `${t("Forget this")}: ${title}, ${when(lesson.at_ms)}`);
  return element(
    "section",
    { className: "card" },
    element("h2", {}, title),
    element("p", {}, `${lesson.where ? `${lesson.where}. ` : ""}${t("You said so {when}.", { when: when(lesson.at_ms) })} ${EFFECTS[lesson.kind]}`),
    element("div", { className: "actions" }, forget),
  );
}

async function show() {
  const { lessons } = await api("/api/learned");
  $("lessons").replaceChildren(...lessons.map(card));
  $("none").hidden = lessons.length > 0;
}

show().catch((error) => say(error.message));

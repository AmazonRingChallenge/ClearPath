// "This was wrong": under a possible obstruction, for the resident. What ClearPath does with it is in learning.py.
import { api, button, element, locale, say, send, t } from "./app.js";

let open = null; // the finding being corrected, so it stays open when the page redraws itself
let names = null;

const UNDO = t("You can undo this in Settings, under What ClearPath has learned.");

/** `found` needs an id, and a name if it has one. `done` redraws the page. */
export function wrong(found, done) {
  const box = element("div", { className: "wrong" });
  const show = (...parts) => box.replaceChildren(...parts);

  const close = () => {
    if (open === found.id) open = null; // someone may have opened another one meanwhile
  };

  const closed = () => {
    close();
    show(button(t("This was wrong"), start, "link"));
  };

  const tell = (body, thanks) => async () => {
    for (const b of box.querySelectorAll("button")) b.disabled = true;
    try {
      const { remembered } = await send("POST", "/api/mistake", { finding: found.id, ...body });
      close();
      box.replaceChildren(); // or the page wouldn't redraw while this is open
      await done();
      say(remembered ? `${thanks} ${UNDO}` : t("Thanks. This one is corrected."), "");
    } catch (error) {
      say(error.message);
      for (const b of box.querySelectorAll("button")) b.disabled = false;
    }
  };

  const chooseName = async () => {
    try {
      names ??= (await api("/api/names")).names;
    } catch (error) {
      say(error.message);
      return;
    }
    const select = element("select", {}, element("option", { value: "" }, t("Something else")));
    const choices = names.filter((name) => name !== found.name).map((name) => ({ name, label: t(name) }));
    choices.sort((a, b) => a.label.localeCompare(b.label, locale));
    for (const { name, label } of choices) select.append(element("option", { value: name }, label));
    const save = () => tell({ kind: "name", name: select.value || null }, t("Thanks. ClearPath will use that when it sees something that looks the same."))();
    show(
      element("label", { className: "field" }, t("What is it?"), select),
      element("div", { className: "actions" }, button(t("Save"), save), button(t("Go back"), start, "secondary")),
    );
    select.focus();
  };

  const choice = (label, hint, onclick) => element("li", {}, button(label, onclick, "secondary"), element("p", { className: "hint" }, hint));

  const start = (event) => {
    open = found.id;
    show(
      element("h3", { tabIndex: -1 }, t("What was wrong?")),
      element(
        "ul",
        { className: "choices" },
        choice(
          t("Nothing is there"),
          t("Only a shadow, a reflection or light on the floor. Furniture that has shifted onto the route counts as something."),
          tell({ kind: "nothing" }, t("Thanks. ClearPath won't point this out again while it looks the same.")),
        ),
        choice(
          t("It belongs there"),
          t("It's meant to be on the route, like a rug. Something else in the same spot is still pointed out."),
          tell({ kind: "belongs" }, t("Thanks. ClearPath won't point this out again while it looks the same.")),
        ),
        choice(
          found.name ? t("It's something else") : t("Tell ClearPath what it is"),
          t("It stays on the list, with the right name."),
          chooseName,
        ),
      ),
      element("div", { className: "actions" }, button(t("Never mind"), closed, "link")),
    );
    if (event) box.querySelector("h3").focus();
  };

  if (open === found.id) start();
  else closed();
  return box;
}

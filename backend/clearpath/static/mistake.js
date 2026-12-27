// "This was wrong": under a possible obstruction, for the resident. What ClearPath does with it is in learning.py.
import { api, button, element, say, send } from "./app.js";

let open = null; // the finding being corrected, so it stays open when the page redraws itself
let names = null;

const UNDO = "You can undo this in Settings, under What ClearPath has learned.";

/** `found` needs an id, and a name if it has one. `done` redraws the page. */
export function wrong(found, done) {
  const box = element("div", { className: "wrong" });
  const show = (...parts) => box.replaceChildren(...parts);

  const closed = () => {
    open = null;
    show(button("This was wrong", start, "link"));
  };

  const tell = (body, thanks) => async () => {
    for (const b of box.querySelectorAll("button")) b.disabled = true;
    try {
      const { remembered } = await send("POST", "/api/mistake", { finding: found.id, ...body });
      open = null;
      await done();
      say(remembered ? `${thanks} ${UNDO}` : "Thanks. This one is corrected.", "");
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
    const select = element("select", {}, element("option", { value: "" }, "Something else"));
    for (const name of [...names].sort()) if (name !== found.name) select.append(element("option", { value: name }, name));
    const save = () => tell({ kind: "name", name: select.value || null }, "Thanks. ClearPath will use that when it sees something that looks the same.")();
    show(
      element("label", { className: "field" }, "What is it?", select),
      element("div", { className: "actions" }, button("Save", save), button("Go back", start, "secondary")),
    );
    select.focus();
  };

  const choice = (label, hint, onclick) => element("li", {}, button(label, onclick, "secondary"), element("p", { className: "hint" }, hint));

  const start = (event) => {
    open = found.id;
    show(
      element("h3", { tabIndex: -1 }, "What was wrong?"),
      element(
        "ul",
        { className: "choices" },
        choice(
          "Nothing is there",
          "Only a shadow, a reflection or light on the floor. Furniture that has shifted onto the route counts as something.",
          tell({ kind: "nothing" }, "Thanks. ClearPath won't point this out again while it looks the same."),
        ),
        choice(
          "It belongs there",
          "It's meant to be on the route, like a rug. Something else in the same spot is still pointed out.",
          tell({ kind: "belongs" }, "Thanks. ClearPath won't point this out again while it looks the same."),
        ),
        choice(
          found.name ? "It's something else" : "Tell ClearPath what it is",
          "It stays on the list, with the right name.",
          chooseName,
        ),
      ),
      element("div", { className: "actions" }, button("Never mind", closed, "link")),
    );
    if (event) box.querySelector("h3").focus();
  };

  if (open === found.id) start();
  else closed();
  return box;
}

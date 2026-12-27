// The Display page: a choice shows straight away, and is saved for the next pages.
import { $, say } from "./app.js";

const form = $("display");
form.onchange = async () => {
  const choices = new FormData(form);
  for (const name of ["theme", "text", "layout"]) document.documentElement.dataset[name] = choices.get(name);
  try {
    const res = await fetch(form.action, { method: "POST", body: new URLSearchParams(choices) });
    if (!res.ok) throw new Error();
    say("Saved.", "");
  } catch {
    say("That couldn't be saved. Check your internet connection and try again.");
  }
};

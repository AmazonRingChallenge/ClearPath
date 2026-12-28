// For pages with several steps in one: shows one <section> of the page and hides the others.
import { $, say, setBack } from "./app.js";

/** `goBack` is what Back at the top of the page does here, if it isn't leaving the page. */
export function showOnly(id, goBack = null) {
  setBack(goBack);
  for (const section of $("main").querySelectorAll(":scope > section")) section.hidden = section.id !== id;
  say("");
  window.scrollTo(0, 0);
  $(id).querySelector("h1")?.focus();
}

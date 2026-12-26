// For pages with several steps in one: shows one <section> of the page and hides the others.
import { $, say } from "./app.js";

export function showOnly(id) {
  for (const section of $("main").querySelectorAll(":scope > section")) section.hidden = section.id !== id;
  say("");
  window.scrollTo(0, 0);
  $(id).querySelector("h1")?.focus();
}

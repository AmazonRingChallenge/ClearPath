// Guided setup on /routes: moves the progress bar as routes.js goes from one step to the next.
import { $ } from "./app.js";

const STEPS = { pick: 1, draw: 2, saved: 3 };

document.addEventListener("clearpath:step", ({ detail }) => {
  const step = STEPS[detail];
  if (!step) return;
  const saved = detail === "saved";
  $("setup-next").hidden = !saved;
  $("setup-step").textContent = saved ? "2 of 3 steps done" : `Step ${step} of 3`;
  [...$("setup").querySelectorAll("li")].forEach((item, index) => {
    item.className = index + 1 < step ? "done" : index + 1 === step && !saved ? "now" : "";
    if (item.className === "now") item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  });
});

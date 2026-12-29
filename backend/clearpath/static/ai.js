// Turning the AI check on or off.
import { $, api, button, say, send, t, when } from "./app.js";

function show({ on, last_ms, last_ok }) {
  $("state").textContent = on ? t("The AI check is on.") : t("The AI check is off.");
  let last = "";
  if (on && !last_ms) last = t("It hasn't been needed yet. It's only asked when something new stays on your route.");
  else if (on && last_ok) last = t("Last asked {when}, and it answered.", { when: when(last_ms) });
  else if (on) last = t("Last asked {when}, but no answer came. ClearPath alerts you as usual when that happens.", { when: when(last_ms) });
  $("last").textContent = last;
  $("last").hidden = !last;
  const change = button(on ? t("Turn off") : t("Turn on the AI check"), async () => {
    change.disabled = true;
    try {
      show(await send("PUT", "/api/ai", { on: !on }));
      say(on ? t("Turned off. Nothing more is sent.") : t("Turned on."), "");
      $("actions").firstChild.focus();
    } catch (error) {
      say(error.message);
      change.disabled = false;
    }
  }, on ? "secondary" : "");
  $("actions").replaceChildren(change);
  $("choice").hidden = false;
}

api("/api/ai").then(show, (error) => say(error.message));

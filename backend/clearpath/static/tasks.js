// Who is taking care of a possible obstruction, in words. For the resident and for family.
import { t, tag, when } from "./app.js";

/** Never more certain than ClearPath is. */
export const obstruction = ({ name }) => (name ? t("Possible obstruction: {name}", { name: t(name) }) : t("Possible obstruction"));

export function taskTag({ state }) {
  if (state === "handling") return tag(t("Being taken care of"), "family");
  if (state === "resolved") return tag(t("Marked as moved"), "check");
  return tag(t("Needs a look"), "alert", "attention");
}

export function taskText({ state, by, yours, at_ms, seen_again }) {
  if (state === "handling") return yours ? t("You're taking care of this.") : t("{name} is taking care of this.", { name: by });
  if (state === "resolved") return t("{name} marked this as moved {when}. It goes away when a new picture shows the route clear.", { name: by, when: when(at_ms) });
  if (seen_again) return t("This was marked as moved, but a newer picture still shows something there.");
  return t("Nobody is taking care of this yet.");
}

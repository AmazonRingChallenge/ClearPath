// Who is taking care of a possible obstruction, in words. For the resident and for family.
import { tag, when } from "./app.js";

/** Never more certain than ClearPath is. */
export const obstruction = ({ name }) => (name ? `Possible obstruction: ${name}` : "Possible obstruction");

export function taskTag({ state }) {
  if (state === "handling") return tag("Being taken care of", "family");
  if (state === "resolved") return tag("Marked as moved", "check");
  return tag("Needs a look", "alert", "attention");
}

export function taskText({ state, by, yours, at_ms, seen_again }) {
  if (state === "handling") return yours ? "You're taking care of this." : `${by} is taking care of this.`;
  if (state === "resolved") return `${by} marked this as moved ${when(at_ms)}. It goes away when a new picture shows the route clear.`;
  if (seen_again) return "This was marked as moved, but a newer picture still shows something there.";
  return "Nobody is taking care of this yet.";
}

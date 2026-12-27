// What ClearPath knows about a camera's route, in words. Used by the home and route pages.
import { sentence, when } from "./app.js";

const DAY = 86_400_000;

const PROBLEMS = {
  moved: {
    title: "The camera may have moved",
    text: "The view doesn't match your clear picture, so the route can't be checked. Put the camera back, or choose a new picture and mark the route again.",
  },
  night: {
    title: "The light is too different to check",
    text: "The newest picture was taken in different light, such as night vision. Add a clear picture taken in that light and ClearPath can check then too.",
  },
  dark: { title: "It was too dark to check", text: "ClearPath will try again with the next picture." },
};

/** kind: "setup", "waiting", "attention", "problem" or "clear". Never says more than the pictures show. */
export function routeState(camera) {
  const { route } = camera;
  if (!route) {
    return {
      kind: "setup",
      title: "Let's set up your walking route",
      text: "Choose a clear picture from your camera and mark where people walk. It takes a couple of minutes.",
    };
  }
  const { status } = route;
  if (!status) {
    return {
      kind: "waiting",
      title: "Ready and waiting",
      text: "Your route is saved. ClearPath checks it the next time your camera sees motion.",
    };
  }
  const checked = status.checked_ms ? `Last checked ${when(status.checked_ms)}.` : "";
  const problem = status.problem ? PROBLEMS[status.problem] : null;
  const count = status.obstructions.length;
  if (count) {
    const what = status.obstructions[0].phrase;
    const title = count === 1 ? `${what ? sentence(what) : "Something"} may be in the way` : `${count} things may be in the way`;
    return { kind: "attention", title, text: checked, problem };
  }
  if (problem) return { kind: "problem", title: problem.title, text: `${problem.text} ${checked}` };
  if (!status.checked_ms) return { kind: "waiting", title: "Ready and waiting", text: "No picture has been checked yet." };
  if (Date.now() - status.checked_ms > DAY) {
    return {
      kind: "waiting",
      title: "No new pictures lately",
      text: `Nothing was flagged when ClearPath last checked, ${when(status.checked_ms)}. It checks again when your camera sees motion.`,
    };
  }
  const watching = status.watching
    ? " Something new was in view. If it's still there in later pictures, ClearPath will let you know here."
    : "";
  return { kind: "clear", title: status.watching ? "Nothing flagged right now" : "Your route looks clear", text: checked + watching };
}

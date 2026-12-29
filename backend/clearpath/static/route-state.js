// What ClearPath knows about a camera's route, in words. Used by the home and route pages.
import { sentence, t, when } from "./app.js";

const DAY = 86_400_000;

const PROBLEMS = {
  moved: {
    title: t("The camera may have moved"),
    text: t("The view doesn't match your clear picture, so the route can't be checked. Put the camera back, or update the route: ClearPath looks for it in a new picture, and you check it."),
  },
  night: {
    title: t("The light is too different to check"),
    text: t("The newest picture was taken in different light, such as night vision. Add a clear picture taken in that light and ClearPath can check then too."),
  },
  missing: {
    title: t("Your clear picture is missing"),
    text: t("ClearPath has nothing to compare new pictures with, so the route isn't being checked. Choose a new clear picture for it."),
  },
  dark: { title: t("It was too dark to check"), text: t("ClearPath will try again with the next picture.") },
};

export const GLARE_GONE = t("Light was shining on the floor in your clear picture, and now it isn't. Until you add a clear picture in this light, ClearPath may miss things the color of the floor.");

/** What to show when ClearPath hasn't answered since `since`. An old "clear" must not look like a new one. */
export function outOfTouch(state, since) {
  const text = t("ClearPath can't be reached, so this may be out of date. It was last updated {when}.", { when: when(since) });
  if (state.kind !== "clear" && state.kind !== "waiting") return { ...state, text: `${state.text} ${text}`.trim() };
  return { kind: "waiting", title: t("Can't get the latest"), text };
}

/** Ring no longer accepts ClearPath's keys. Only the resident can change that. */
export const refused = () => ({
  kind: "problem",
  refused: true,
  title: t("ClearPath lost its connection to Ring"),
  text: t("No new pictures arrive, so your routes aren't being checked. To connect again, open ClearPath in the Ring app."),
});

/** kind: "setup", "waiting", "attention", "problem" or "clear". Never says more than the pictures show. */
export function routeState(camera) {
  const { route } = camera;
  if (!route) {
    return {
      kind: "setup",
      title: t("Let's set up your walking route"),
      text: t("Choose a clear picture from your camera and mark where people walk. It takes a couple of minutes."),
    };
  }
  const { status } = route;
  if (!status) {
    return {
      kind: "waiting",
      title: t("Ready and waiting"),
      text: t("Your route is saved. ClearPath checks it the next time your camera sees motion."),
    };
  }
  const checked = status.checked_ms ? t("Last checked {when}.", { when: when(status.checked_ms) }) : "";
  const problem = status.problem ? PROBLEMS[status.problem] : null;
  const count = status.obstructions.length;
  if (count) {
    const what = status.obstructions[0].phrase;
    let title = t("Something may be in the way");
    if (count > 1) title = t("{count} things may be in the way", { count });
    else if (what) title = t("{Thing} may be in the way", { Thing: sentence(what), thing: what });
    return { kind: "attention", title, text: checked, problem };
  }
  if (problem) return { kind: "problem", moved: status.problem === "moved", title: problem.title, text: `${problem.text} ${checked}` };
  if (status.behind) {
    return {
      kind: "waiting",
      title: t("Not checked yet"),
      text: `${t("There are newer pictures that ClearPath couldn't check so far. It keeps trying.")} ${checked}`.trim(),
    };
  }
  if (!status.checked_ms) return { kind: "waiting", title: t("Ready and waiting"), text: t("No picture has been checked yet.") };
  if (Date.now() - status.checked_ms > DAY) {
    return {
      kind: "waiting",
      quiet: true,
      title: t("No new pictures lately"),
      text: t("Nothing was flagged when ClearPath last checked, {when}. It checks again when your camera sees motion.", {
        when: when(status.checked_ms),
      }),
    };
  }
  const watching = status.watching
    ? ` ${t("Something new was in view. If it's still there in later pictures, ClearPath will let you know here.")}`
    : "";
  const glare = status.glare_gone ? ` ${GLARE_GONE}` : "";
  // Never "looks clear" while ClearPath and the AI disagree.
  const doubted = status.doubted ? ` ${t("ClearPath noticed something, but the AI check saw nothing there. The picture is in History.")}` : "";
  const title = status.watching || status.doubted ? t("Nothing flagged right now") : t("Your route looks clear");
  return { kind: "clear", title, text: checked + watching + doubted + glare };
}

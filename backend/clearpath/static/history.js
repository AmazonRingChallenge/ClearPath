// History: what was flagged, newest day first.
import { $, api, dayName, element, imageUrl, say, sentence, stage, tag, timeOf, when } from "./app.js";

const ENDINGS = {
  cleared: (f) => `Seen clear ${when(f.ended_ms)}.`,
  dismissed: (f) => `Marked as nothing in the way ${when(f.ended_ms)}.`,
  restarted: (f) => `ClearPath started watching afresh ${when(f.ended_ms)}, because the route or its clear pictures changed.`,
};

const TAGS = {
  cleared: () => tag("Cleared", "check"),
  dismissed: () => tag("Not an obstruction", "check"),
  restarted: () => tag("Watching restarted", "history"),
};

function entry(found, cameraName) {
  const picture = stage({
    src: imageUrl("picture", found.camera, found.seen_ms),
    alt: "Picture of the walking route, with a yellow box around the possible obstruction",
    box: found.box,
    onerror: () => details.remove(), // pictures are deleted after 7 days
  });
  const details = element("details", {}, element("summary", {}, "Show the picture"), picture);
  return element(
    "section",
    { className: "card" },
    found.ended ? TAGS[found.ended]() : tag("Still there", "alert", "attention"),
    element("h3", {}, `${cameraName}Flagged at ${timeOf(found.flagged_ms)}`),
    element(
      "p",
      {},
      `First seen ${when(found.first_ms)}. ${found.ended ? ENDINGS[found.ended](found) : `Last seen ${when(found.seen_ms)}.`}`,
    ),
    details,
  );
}

function empty() {
  return element(
    "div",
    { className: "hero" },
    element("img", { alt: "", src: "/static/scene-clear.svg" }),
    element(
      "div",
      {},
      element("h2", {}, "Nothing flagged so far"),
      element("p", {}, "When something stays on your walking route, it will be listed here with the times it was seen."),
    ),
  );
}

try {
  const [{ findings }, { cameras }] = await Promise.all([api("/api/history"), api("/api/cameras")]);
  const name = (id) => {
    const index = cameras.findIndex((c) => c.id === id);
    return cameras.length > 1 && index >= 0 ? `Camera ${index + 1}: ` : "";
  };
  const parts = [];
  let day = null;
  for (const found of findings) {
    if (dayName(found.flagged_ms) !== day) {
      day = dayName(found.flagged_ms);
      parts.push(element("h2", {}, sentence(day)));
    }
    parts.push(entry(found, name(found.camera)));
  }
  $("history").replaceChildren(...(parts.length ? parts : [empty()]));
} catch (error) {
  $("history").replaceChildren();
  say(error.message);
}

// A picture to drag across: the approved clear picture on one side, what's there now on the other.
import { element, stage, t } from "./app.js";

/** Like stage(), with `before`, the address of the clear picture. Without one, or if it's gone, it's just the stage. */
export function compare({ before, now = t("Now"), ...picture }) {
  const el = stage(picture);
  if (!before) return el;
  const clear = element("img", { className: "before", alt: "", src: before, draggable: false });
  const range = element("input", { type: "range", min: 0, max: 100, ariaLabel: t("How much of the clear picture to show") });
  const extras = [
    clear,
    element("span", { className: "label left" }, t("Clear")),
    element("span", { className: "label right" }, now),
    range,
    element("span", { className: "handle" }),
  ];
  const cut = (percent) => {
    range.value = Math.min(100, Math.max(0, percent));
    el.style.setProperty("--cut", `${range.value}%`);
  };
  range.oninput = () => cut(range.value);
  const follow = (event) => {
    const box = el.getBoundingClientRect();
    cut(((event.clientX - box.left) / box.width) * 100);
  };
  el.onpointerdown = (event) => {
    if (event.button !== 0 || !el.classList.contains("compare")) return;
    el.setPointerCapture(event.pointerId);
    follow(event);
    el.onpointermove = follow;
  };
  el.onpointerup = el.onpointercancel = () => (el.onpointermove = null);
  clear.onerror = () => {
    el.classList.remove("compare");
    extras.forEach((extra) => extra.remove());
  };
  el.classList.add("compare");
  el.append(...extras);
  // Start just left of the yellow box, so what's in the way is in full view.
  cut(picture.box ? Math.min(50, Math.max(8, picture.box[0] * 100 - 4)) : 50);
  return el;
}

/** The clear picture that belongs to a finding, or null if the route's picture was replaced since. */
export function clearPicture(camera, firstMs) {
  return camera?.route && camera.route.taken_ms <= firstMs ? camera.route.taken_ms : null;
}

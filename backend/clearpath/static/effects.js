// The light that follows the cursor, and the bubbles when something is pressed. Decoration only:
// it works on anything pressable, now or added later, and nothing depends on it.
const PRESSABLE = "button:not(.corner, .plus), .button, a.row, .tabs a";
const calm = matchMedia("(prefers-reduced-motion: reduce)");

const target = (event) => {
  const el = event.target.closest?.(PRESSABLE);
  if (!el || el.disabled) return null;
  el.classList.add("lively");
  return el;
};

document.addEventListener("pointerover", target, { passive: true });

document.addEventListener(
  "pointermove",
  (event) => {
    if (event.pointerType !== "mouse") return;
    const el = target(event);
    if (!el) return;
    const box = el.getBoundingClientRect();
    el.style.setProperty("--x", `${event.clientX - box.left}px`);
    el.style.setProperty("--y", `${event.clientY - box.top}px`);
  },
  { passive: true },
);

function float(parent, className, x, y, keyframes, duration) {
  const dot = document.createElement("span");
  dot.className = className;
  dot.setAttribute("aria-hidden", "true");
  parent.append(dot);
  const animation = dot.animate(
    keyframes.map(({ dx = 0, dy = 0, scale, opacity }) => ({ transform: `translate(${x + dx}px, ${y + dy}px) scale(${scale})`, opacity })),
    { duration, easing: "cubic-bezier(.2, .7, .3, 1)" },
  );
  animation.onfinish = animation.oncancel = () => dot.remove();
}

document.addEventListener(
  "pointerdown",
  (event) => {
    const el = target(event);
    if (!el || event.button !== 0 || calm.matches || !el.animate) return;
    const box = el.getBoundingClientRect();
    const reach = [{ scale: 0.4, opacity: 0.6 }, { scale: Math.max(box.width, 120) / 8, opacity: 0 }];
    float(el, "ring", event.clientX - box.left, event.clientY - box.top, reach, 650);
    for (let i = 0; i < 9; i++) {
      const [angle, far, size] = [(i / 9) * 2 * Math.PI + Math.random() * 0.6, 30 + Math.random() * 40, 0.4 + Math.random() * 0.7];
      const [dx, dy] = [Math.cos(angle) * far, Math.sin(angle) * far * 0.75];
      const path = [
        { scale: 0.1, opacity: 1 },
        { dx, dy, scale: size, opacity: 0.95 },
        { dx: dx * 1.15, dy: dy - 26, scale: size * 1.1, opacity: 0 },
      ];
      float(document.body, "bubble", event.clientX, event.clientY, path, 700 + Math.random() * 500);
    }
  },
  { passive: true },
);

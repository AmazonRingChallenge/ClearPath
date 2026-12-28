// A small moment when something flagged is gone again: a few bubbles rising over the big picture.
const KEY = "clearpath-open"; // the findings that were open when this device last looked. tidy.js removes it.
const KEEP = 7 * 86_400_000;
const COLORS = ["#ff7a2e", "#86e0ae", "#ffd9b8", "#fff"];

/** Whether something this device showed as open has cleared since. Also remembers what's open now. */
export function justCleared(findings, home) {
  let before = [];
  try {
    const kept = JSON.parse(localStorage.getItem(KEY));
    // Not what was open in another home, for a device that several people use.
    if (kept?.home === home && Date.now() - kept.at < KEEP) before = kept.open;
    localStorage.setItem(KEY, JSON.stringify({ home, at: Date.now(), open: findings.filter((f) => !f.ended).map((f) => f.id) }));
  } catch {
    // No storage, such as in a private window: no bubbles.
  }
  return findings.some((f) => f.ended === "cleared" && before.includes(f.id));
}

export function celebrate(over) {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches || !over.animate) return;
  const { left, width, bottom } = over.getBoundingClientRect();
  const rise = Math.min(bottom, innerHeight);
  for (let i = 0; i < 28; i++) {
    const dot = document.createElement("span");
    dot.className = "bubble";
    dot.setAttribute("aria-hidden", "true");
    dot.style.background = COLORS[i % COLORS.length];
    document.body.append(dot);
    const [x, up, size] = [left + Math.random() * width, 180 + Math.random() * 280, 0.5 + Math.random() * 1.1];
    const animation = dot.animate(
      [
        { transform: `translate(${x}px, ${rise}px) scale(0)`, opacity: 0 },
        { transform: `translate(${x + 12}px, ${rise - up * 0.4}px) scale(${size})`, opacity: 0.9, offset: 0.3 },
        { transform: `translate(${x - 12}px, ${rise - up}px) scale(${size * 0.8})`, opacity: 0 },
      ],
      { duration: 1600 + Math.random() * 900, delay: Math.random() * 500, easing: "ease-out", fill: "backwards" },
    );
    animation.onfinish = animation.oncancel = () => dot.remove();
  }
}

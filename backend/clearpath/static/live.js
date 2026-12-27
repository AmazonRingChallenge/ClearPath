// Keeps a page up to date by itself while it's being looked at.
import { api } from "./app.js";

const [OFTEN, SELDOM] = [20_000, 60_000];
const LONG = 10 * 60_000; // open this long, like on a tablet in the kitchen, it asks less often

/** Calls `refresh` when something about the route, its findings or its tasks has changed. */
export function live(refresh) {
  const opened = Date.now();
  let version = null;
  const check = async () => {
    if (!document.hidden) {
      try {
        const now = (await api("/api/changes")).version;
        if (version !== null && now !== version) await refresh();
        version = now;
      } catch {
        // Offline for a moment: the next check will tell.
      }
    }
    setTimeout(check, Date.now() - opened > LONG ? SELDOM : OFTEN);
  };
  check();
  // Coming back to the page later should show how things are now, without a wait.
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
}

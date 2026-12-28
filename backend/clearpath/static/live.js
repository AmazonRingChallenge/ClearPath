// Keeps a page up to date by itself while it's being looked at, and says so when it can't.
import { api } from "./app.js";

const [OFTEN, SELDOM] = [20_000, 60_000];
const LONG = 10 * 60_000; // open this long, like on a tablet in the kitchen, it asks less often
const OUT_OF_TOUCH = 150_000; // without an answer for this long, what's on the page may be old

// It keeps the icons and an offline page (sw.js), so losing the connection doesn't leave holes.
navigator.serviceWorker?.register("/sw.js").catch(() => {});

/**
 * Runs `check` again and again, and right away when someone comes back to the page.
 * `tick(outOfTouch)` runs every time too, also without a connection: what was true an hour ago may not be now.
 */
export function keepChecking(check, tick) {
  const opened = Date.now();
  let answered = Date.now();
  let timer = null;
  let running = false;
  const run = async () => {
    if (running) return;
    running = true;
    clearTimeout(timer);
    try {
      if (!document.hidden) {
        await check();
        answered = Date.now();
      }
    } catch {
      // Offline for a moment: the next check will tell.
    }
    if (!document.hidden) tick(Date.now() - answered > OUT_OF_TOUCH ? answered : null);
    running = false;
    timer = setTimeout(run, Date.now() - opened > LONG ? SELDOM : OFTEN);
  };
  timer = setTimeout(run, OFTEN);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) run();
  });
  addEventListener("online", run);
}

/** Calls `refresh` when something about the route, its findings or its tasks has changed. It may answer
 * false, "not now", and is asked again later. */
export function live(refresh, tick) {
  let version = null;
  const look = async () => {
    const now = (await api("/api/changes")).version;
    if (version !== null && now !== version && (await refresh()) === false) return;
    version = now;
  };
  look().catch(() => {});
  keepChecking(look, tick);
}

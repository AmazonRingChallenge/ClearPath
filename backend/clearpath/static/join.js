// Accepting an invitation. The token is after the # in the link, which browsers never send to a server.
import { $, say, send, t } from "./app.js";
import { showOnly } from "./sections.js";

const token = location.hash.slice(1);
const KEY = "clearpath-join";

/** An invitation works once. If the answer to Join gets lost, this proves for a few minutes that the same tab is asking again. */
function attempt({ make }) {
  try {
    const kept = JSON.parse(sessionStorage.getItem(KEY));
    if (kept?.token === token) return kept.attempt;
  } catch {
    // Not there, or no storage.
  }
  if (!make) return null;
  const fresh = [...crypto.getRandomValues(new Uint8Array(24))].map((b) => b.toString(16).padStart(2, "0")).join("");
  try {
    sessionStorage.setItem(KEY, JSON.stringify({ token, attempt: fresh }));
  } catch {
    // Then it only lasts as long as this page.
  }
  return fresh;
}

let mine = attempt({ make: false });

async function join() {
  mine ??= attempt({ make: true });
  const joined = await send("POST", "/api/join", { token, attempt: mine });
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // Nothing to remove.
  }
  location.replace(`/shared#${joined.home}`);
}

function failed(error, again) {
  if (error.unreachable) {
    showOnly("offline");
    $("try-again").onclick = again;
    return;
  }
  showOnly("used");
  say(error.message);
}

async function pressJoin() {
  $("join").disabled = $("try-again").disabled = true;
  try {
    await join();
  } catch (error) {
    failed(error, pressJoin);
  } finally {
    $("join").disabled = $("try-again").disabled = false;
  }
}

async function start() {
  let invite;
  try {
    invite = await send("POST", "/api/join/look", { token });
  } catch (error) {
    // Joined in this tab a moment ago, but the page never heard back?
    if (!error.unreachable && mine) await pressJoin();
    else failed(error, start);
    return;
  }
  const home = invite.home_name;
  $("title").textContent = t("{home} invited you to help", { home });
  $("hello").textContent = t(
    "Hello {name}. ClearPath tells you when something may have been left on a walking route in {home}'s home, so you can help clear it.",
    { name: invite.name, home },
  );
  $("sees").textContent = invite.pictures
    ? t("You'll see pictures from inside {home}'s home. Please keep them to yourself.", { home })
    : t("You'll see that something may be in the way, and since when. You won't see pictures.");
  $("join").onclick = pressJoin;
  showOnly("invitation");
}
start();

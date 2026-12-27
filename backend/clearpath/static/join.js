// Accepting an invitation. The token is after the # in the link, which browsers never send to a server.
import { $, say, send } from "./app.js";
import { showOnly } from "./sections.js";

const token = location.hash.slice(1);

async function start() {
  try {
    const invite = await send("POST", "/api/join/look", { token });
    $("title").textContent = `${invite.home_name} invited you to help`;
    $("hello").textContent = `Hello ${invite.name}. ClearPath tells you when something may have been left on a walking route in ${invite.home_name}'s home, so you can help clear it.`;
    $("sees").textContent = invite.pictures
      ? `You'll see pictures from inside ${invite.home_name}'s home. Please keep them to yourself.`
      : "You'll see that something may be in the way, and since when. You won't see pictures.";
    $("join").onclick = async () => {
      $("join").disabled = true;
      try {
        const { home } = await send("POST", "/api/join", { token });
        location.replace(`/shared#${home}`);
      } catch (error) {
        showOnly("used");
        say(error.message);
      }
    };
    showOnly("invitation");
  } catch {
    showOnly("used");
  }
}
start();

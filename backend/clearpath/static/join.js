// Accepting an invitation. The token is after the # in the link, which browsers never send to a server.
import { $, say, send, t } from "./app.js";
import { showOnly } from "./sections.js";

const token = location.hash.slice(1);

async function start() {
  try {
    const invite = await send("POST", "/api/join/look", { token });
    const home = invite.home_name;
    $("title").textContent = t("{home} invited you to help", { home });
    $("hello").textContent = t(
      "Hello {name}. ClearPath tells you when something may have been left on a walking route in {home}'s home, so you can help clear it.",
      { name: invite.name, home },
    );
    $("sees").textContent = invite.pictures
      ? t("You'll see pictures from inside {home}'s home. Please keep them to yourself.", { home })
      : t("You'll see that something may be in the way, and since when. You won't see pictures.");
    $("join").onclick = async () => {
      $("join").disabled = true;
      try {
        const joined = await send("POST", "/api/join", { token });
        location.replace(`/shared#${joined.home}`);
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

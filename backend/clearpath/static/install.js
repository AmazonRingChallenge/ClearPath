// The Install page: shows only the steps for this phone, or a button where the browser has one.
import { $ } from "./app.js";

// So that opening it without a connection shows a page of ours instead of the browser's.
navigator.serviceWorker?.register("/sw.js").catch(() => {});

const parts = [...document.querySelectorAll("[data-for]")];
const show = (...names) => parts.forEach((part) => (part.hidden = !names.includes(part.dataset.for)));

const agent = navigator.userAgent;
// An iPad says it's a Mac, but Macs have no touch screen.
const apple = /iPhone|iPad|iPod/.test(agent) || (/Macintosh/.test(agent) && navigator.maxTouchPoints > 1);
const installed = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;

if (installed) show("installed");
else if (apple) show("iphone");
else if (/Android/.test(agent)) show("android");

// Chrome and Edge, on phones and computers, let a page open their own install window.
addEventListener("beforeinstallprompt", (event) => {
  event.preventDefault();
  show("button");
  $("add").onclick = async () => {
    await event.prompt();
    const { outcome } = await event.userChoice;
    if (outcome === "accepted") show("installed");
    else show("android"); // the window opens only once, so explain the menu instead
  };
});

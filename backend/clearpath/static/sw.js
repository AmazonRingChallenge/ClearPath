// Runs in the background to show ClearPath's notifications (sent by push.py). It keeps no pages or pictures.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let note = {};
  try {
    note = event.data.json();
  } catch {
    // Browsers insist that every message shows something.
  }
  event.waitUntil(
    self.registration.showNotification(note.title || "ClearPath", {
      body: note.body || "Open ClearPath to see what's new.",
      tag: note.tag || "clearpath",
      icon: "/static/touch-icon.png",
      data: { url: note.url || "/" },
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(event.notification.data.url, self.location.origin);
  if (url.origin !== self.location.origin) return;
  // A new address every time. Otherwise a page that's open already would only scroll, and stay out of date.
  url.searchParams.set("from", Date.now());
  event.waitUntil(
    (async () => {
      const open = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      for (const page of open) {
        try {
          await page.focus();
          await page.navigate(url.href);
          return;
        } catch {
          // This one can't be used; try the next, or open a new one.
        }
      }
      await self.clients.openWindow(url.href);
    })(),
  );
});

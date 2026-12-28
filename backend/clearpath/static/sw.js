// Runs in the background to show ClearPath's notifications (sent by push.py), and a page of its own when
// there is no connection. That page and what it needs to look right are all it keeps: never a page about
// a home, an answer from the server or a picture, which would outlast signing out.
const KEPT = "clearpath-offline-1";
const OFFLINE = "/offline";
const PARTS = ["/static/app.css", "/static/logo.svg", "/static/icons.svg", "/static/figtree.woff2"];

self.addEventListener("install", (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches
      .open(KEPT)
      .then((cache) => cache.addAll([OFFLINE, ...PARTS]))
      .catch(() => {}), // notifications work without it
  );
});
self.addEventListener("activate", (event) =>
  event.waitUntil(
    (async () => {
      for (const name of await caches.keys()) if (name !== KEPT) await caches.delete(name);
      await self.clients.claim();
    })(),
  ),
);

self.addEventListener("fetch", (event) => {
  const { request } = event;
  const { origin, pathname } = new URL(request.url);
  if (request.method !== "GET" || origin !== self.location.origin) return;
  if (request.mode === "navigate") {
    event.respondWith(fetch(request).catch(async () => (await caches.match(OFFLINE)) ?? Response.error()));
  } else if (PARTS.includes(pathname)) {
    event.respondWith(fetch(request).catch(async () => (await caches.match(pathname)) ?? Response.error()));
  }
});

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

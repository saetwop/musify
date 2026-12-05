// Keeps the Musify app itself available offline. Songs live in IndexedDB, not here.
const CACHE = "musify-v4";
const SHELL = [
  "./", "index.html", "css/app.css", "js/app.js", "js/db.js", "js/pc.js", "js/color.js",
  "fonts/PlusJakartaSans-latin.woff2", "icons/icon.svg", "icons/icon-180.png", "manifest.webmanifest",
];

self.addEventListener("install", (e) => {
  // "reload" skips the browser's HTTP cache (GitHub Pages lets it keep files 10 minutes)
  e.waitUntil(caches.open(CACHE)
    .then((c) => c.addAll(SHELL.map((u) => new Request(u, { cache: "reload" }))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

// Network first, so an update shows on the next refresh; the saved copy is only for when you're offline.
self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET" || new URL(req.url).origin !== self.location.origin) return;
  const nav = req.mode === "navigate";
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const key = nav ? "./" : req;
    try {
      const res = await fetch(nav ? req.url : req, { cache: "no-cache" });
      if (res.ok) cache.put(key, res.clone());
      return res;
    } catch {
      return (await cache.match(key, { ignoreSearch: nav })) || Response.error();
    }
  })());
});

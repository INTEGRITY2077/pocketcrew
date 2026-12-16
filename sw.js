const CACHE = "gw-shell-v13";
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c =>
    c.addAll(["/dashboard", "/manifest.webmanifest", "/icon-192.png"])));
  self.skipWaiting();
});
self.addEventListener("activate", e => e.waitUntil(clients.claim()));
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" ||
      ["/agents", "/jobs", "/collab", "/whoami", "/files", "/updates", "/export", "/svc", "/session", "/links", "/graph", "/pair", "/admin"]
        .some(p => url.pathname.startsWith(p))) return;
  e.respondWith(fetch(e.request).then(r => {
    const copy = r.clone();
    caches.open(CACHE).then(c => c.put(e.request, copy));
    return r;
  }).catch(() => caches.match(e.request)));
});

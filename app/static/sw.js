// Only here so browsers treat the page as an installable app. No fetch handler on purpose:
// live streams, Range requests for album tracks and the 3 s state polling all go straight
// to the network, exactly as without a service worker.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

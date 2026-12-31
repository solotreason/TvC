/**
 * TvC - Timecard Viewer Service Worker (sw.js)
 * Provides 100% offline capability for iPhone (iOS PWA), Android, and desktop browsers.
 * Caches core application shell, styles, scripts, brand icons, and recent API responses.
 */
const CACHE_NAME = 'tvc-timecard-b2026123002';

const STATIC_PRECACHE = [
  '/',
  '/static/manifest.json',
  '/static/styles.css',
  '/static/tailwind.css',
  '/static/icons.js',
  '/static/modal_manager.js',
  '/static/paychecks_ui.js',
  '/static/ota_cloud.js',
  '/static/app.js',
  '/static/android_bridge.js',
  '/static/favicon.svg',
  '/static/favicon.png',
  '/static/icon-192.png',
  '/static/icon-512.png'
];

// Install: Pre-cache core shell
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => {
      return cache.addAll(STATIC_PRECACHE).catch((err) => {
        console.warn('[SW] Pre-cache partial warning:', err);
      });
    }).then(() => self.skipWaiting())
  );
});

// Activate: Clean up outdated caches
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => {
      return Promise.all(
        keys.map((key) => {
          if (key !== CACHE_NAME) {
            return caches.delete(key);
          }
        })
      );
    }).then(() => self.clients.claim())
  );
});

// Fetch: Strategy depending on request type
self.addEventListener('fetch', (event) => {
  // Android standalone WebView serves local APK/OTA assets directly via shouldInterceptRequest;
  // bypass Service Worker CacheStorage on appassets.local to prevent stale OTA shadowing and duplicate I/O.
  if (self.location && self.location.hostname === 'appassets.local') {
    return;
  }

  const req = event.request;
  const url = new URL(req.url);

  // Ignore non-GET requests (e.g. POST /api/sync)
  if (req.method !== 'GET') {
    return;
  }

  // 1. Navigation requests (Opening the app / page refresh) -> Network-first with cached index fallback
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req)
        .then((response) => {
          if (response && response.status === 200) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put('/', clone));
          }
          return response;
        })
        .catch(() => {
          return caches.match('/') || caches.match('/index.html');
        })
    );
    return;
  }

  // 2. Dynamic status/auth/sync/snapshot endpoints: Network-only (never stale-cache status or unencrypted snapshots)
  if (url.pathname.startsWith('/api/status') || url.pathname.startsWith('/api/auth/') || url.pathname.startsWith('/api/ota/') || url.pathname.startsWith('/api/sync') || url.pathname.endsWith('/snapshot')) {
    return;
  }

  // 3. API data endpoints (weeks, details, archive) -> Network-first with Cache fallback for offline viewing
  if (url.pathname.startsWith('/api/')) {
    event.respondWith(
      fetch(req)
        .then((response) => {
          if (response && response.status === 200) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
          }
          return response;
        })
        .catch(() => {
          return caches.match(req).then((cached) => {
            if (cached) return cached;
            return new Response(
              JSON.stringify({ offline: true, message: 'Offline mode active. Using cached records.' }),
              { headers: { 'Content-Type': 'application/json' } }
            );
          });
        })
    );
    return;
  }

  // 4. Static JS/CSS -> Network-first with cache fallback (prevents stale UI bugs on desktop refresh)
  if (url.pathname.endsWith('.js') || url.pathname.endsWith('.css')) {
    event.respondWith(
      fetch(req)
        .then((networkRes) => {
          if (networkRes && networkRes.status === 200) {
            const clone = networkRes.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
          }
          return networkRes;
        })
        .catch(() => caches.match(req))
    );
    return;
  }

  // 5. Other static assets (Fonts, Images, Icons) -> Cache-first with background refresh
  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) {
        // Fetch in background to update cache for next time (Stale-While-Revalidate)
        fetch(req).then((networkRes) => {
          if (networkRes && networkRes.status === 200) {
            const clone = networkRes.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
          }
        }).catch(() => {});
        return cached;
      }
      return fetch(req).then((networkRes) => {
        if (networkRes && networkRes.status === 200) {
          const clone = networkRes.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
        }
        return networkRes;
      });
    })
  );
});


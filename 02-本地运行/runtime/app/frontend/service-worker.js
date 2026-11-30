/* HeatShield Stage12 shell cache. Dynamic business data is deliberately network-only. */
const CACHE_NAME = 'heatshield-shell-e11-desktop-v20';
const SHELL_ASSETS = [
  '/',
  '/index.html',
  '/tokens.css',
  '/worker/index.html',
  '/worker/worker.css',
  '/worker/worker.js',
  '/supervisor/index.html',
  '/supervisor/supervisor.css',
  '/supervisor/supervisor.js',
  '/demo/index.html',
  '/demo/demo.css',
  '/demo/demo.js',
  '/connect/index.html',
  '/connect/connect.css',
  '/connect/connect.js',
  '/shared/api.js',
  '/shared/cloud-validation.js',
  '/shared/schedule-jobs.js',
  '/shared/schedule-time.js',
  '/shared/schedule-results.js',
  '/shared/scenario-notice.js',
  '/shared/task-provenance.js',
  '/shared/weather-policy.js',
  '/shared/error-mapper.js',
  '/shared/formatters.js',
  '/shared/map-shared.js',
  '/shared/view-model.js',
  '/shared/product-notices.js',
  '/vendor/maplibre-gl.css',
  '/vendor/maplibre-gl.js',
  '/manifest.webmanifest',
  '/icons/icon-192.svg',
  '/icons/icon-512.svg'
];

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((key) => key.startsWith('heatshield-shell-') && key !== CACHE_NAME).map((key) => caches.delete(key)))).then(() => self.clients.claim()));
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || request.method !== 'GET') return;

  // Never cache current/forecast/route/schedule/search/plan or any other API payload.
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/tile/')) {
    event.respondWith(fetch(request));
    return;
  }

  const isNavigation = request.mode === 'navigate';
  const isShellAsset = SHELL_ASSETS.some((asset) => new URL(asset, self.location.origin).pathname === url.pathname);
  if (!isNavigation && !isShellAsset) return;

  if (isNavigation) {
    const role = url.pathname.split('/')[1];
    const fallback = ['worker', 'supervisor', 'demo', 'connect'].includes(role) ? `/${role}/index.html` : '/index.html';
    event.respondWith(fetch(request).then((response) => {
      if (response.ok) {
        const copy = response.clone();
        event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.put(request, copy)));
      }
      return response;
    }).catch(async () => (await caches.match(request)) || (await caches.match(fallback)) || Response.error()));
    return;
  }

  // Entry scripts may carry a version query while their imports do not. Reading
  // imports cache-first can mix releases and fail module loading after an update.
  event.respondWith(fetch(request).then((response) => {
    if (response.ok) {
      const copy = response.clone();
      event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.put(request, copy)));
    }
    return response;
  }).catch(async () => (await caches.match(request)) || Response.error()));
});

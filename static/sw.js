const CACHE_NAME = 'swaraj-grocery-v16';
const STATIC_ASSETS = [
  '/',
  '/static/manifest.json',
  '/static/icon-192.png',
  '/static/icon-512.png'
];

self.addEventListener('install', function (event) {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return cache.addAll(STATIC_ASSETS).catch(function () {});
    })
  );
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.filter(function (key) {
          return key !== CACHE_NAME;
        }).map(function (key) {
          return caches.delete(key);
        })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

function offlineFallbackResponse() {
  const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Shree Super Mart - Offline</title>
  <style>
    body {
      margin: 0;
      font-family: system-ui, -apple-system, sans-serif;
      background: linear-gradient(180deg, #FBF8F3 0%, #F4EFE6 100%);
      color: #0F172A;
      display: flex;
      min-height: 100vh;
      align-items: center;
      justify-content: center;
      padding: 20px;
      text-align: center;
    }
    .card {
      background: #FFFFFF;
      border: 1px solid #E7E2D8;
      border-radius: 24px;
      padding: 32px 24px;
      max-width: 380px;
      width: 100%;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.08);
    }
    .icon-wrap {
      width: 64px;
      height: 64px;
      margin: 0 auto 12px;
      border-radius: 18px;
      overflow: hidden;
      border: 2px solid #0F766E;
      background: #0F766E;
    }
    .icon-wrap img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }
    .badge {
      display: inline-block;
      background: #FFF7ED;
      color: #EA580C;
      border: 1px solid #FED7AA;
      font-weight: 800;
      font-size: 11px;
      padding: 4px 12px;
      border-radius: 999px;
      margin-bottom: 10px;
    }
    h1 {
      margin: 0 0 8px;
      font-size: 22px;
      font-weight: 900;
    }
    p {
      margin: 0 0 20px;
      font-size: 13px;
      color: #475569;
      line-height: 1.5;
    }
    button {
      background: #0F766E;
      color: #FFFFFF;
      border: 0;
      border-radius: 14px;
      padding: 12px 20px;
      font-size: 13px;
      font-weight: 800;
      cursor: pointer;
      width: 100%;
    }
    button:hover {
      background: #115E59;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="icon-wrap">
      <img src="/static/icon-192.png" alt="Shree Super Mart">
    </div>
    <div class="badge">Shree Super Mart • KATOL</div>
    <h1>No Internet Connection</h1>
    <p>Check your mobile data or Wi-Fi connection to browse fresh groceries, pack variants, and place your order.</p>
    <button type="button" onclick="window.location.reload()">🔄 Try Again</button>
  </div>
</body>
</html>`;

  return new Response(html, {
    status: 503,
    statusText: 'Service Unavailable',
    headers: { 'Content-Type': 'text/html; charset=UTF-8' }
  });
}

self.addEventListener('fetch', function (event) {
  const req = event.request;

  // Never intercept non-GET requests (like checkout/login POST forms)
  if (req.method !== 'GET') {
    return;
  }

  const url = new URL(req.url);

  // Page navigations: Network-first with friendly offline fallback
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req).catch(function () {
        return caches.match(req).then(function (cached) {
          return cached || offlineFallbackResponse();
        });
      })
    );
    return;
  }

  // Same-origin static assets: Stale-while-revalidate
  if (url.origin === self.location.origin && url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.match(req).then(function (cached) {
        const networkFetch = fetch(req).then(function (res) {
          if (res && res.status === 200) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then(function (cache) {
              cache.put(req, copy);
            });
          }
          return res;
        }).catch(function () {
          return cached;
        });
        return cached || networkFetch;
      })
    );
  }
});
self.addEventListener('fetch', function (event) {
  const url = new URL(event.request.url);
  if (url.pathname === '/' || url.pathname.startsWith('/api/promo_banners')) {
    event.respondWith(
      fetch(event.request, { cache: 'no-store' }).catch(function () { return caches.match(event.request); })
    );
  }
});
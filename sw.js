/* Service worker: makes the dashboard installable and usable offline.
 *
 * Strategy
 *  - Same-origin files (page + data JSON): NETWORK FIRST. Fresh data whenever there's signal; if the network
 *    fails or takes longer than TIMEOUT_MS, the copy saved on the device is used, and the network response
 *    still refreshes that copy in the background when it arrives.
 *  - Chart/export libraries from CDNs: cache first (versioned URLs never change).
 *  - Everything else (live NYC Open Data queries, map tiles): not intercepted, so maps show areas and points
 *    offline but no street basemap.
 *
 * Bump VERSION when this file's caching logic or PRECACHE list changes; old caches are deleted on activate.
 * Ordinary page/data updates do NOT need a bump (network first already picks them up).
 */
const VERSION = '2026-12-22.2';
const CORE = 'core-' + VERSION, RUNTIME = 'runtime-' + VERSION;
const TIMEOUT_MS = 4000;

// Saved on install so every tab works offline even if it was never opened.
const PRECACHE = [
  './', 'index.html', 'manifest.webmanifest',
  'icons/icon-192.png', 'icons/icon-512.png', 'icons/apple-touch-icon.png',
  'core_data.json', 'crime_monthly.json',
  'shootings.json', 'shootings_monthly.json', 'arrests.json', 'arrests_monthly.json',
  'traffic.json', 'traffic_monthly.json', 'traffic_factors.json', 'citations.json', 'citations_monthly.json',
  'complaints311.json', 'c311_monthly.json', 'wait311.json',
  'n911.json', 'n911_monthly.json', 'n911_types.json', 'n911_resp.json', 'n911_pi.json', 'n911_pi_monthly.json',
  'boundaries/index.json', 'boundaries/population.json', 'boundaries/web/precincts.geojson',
  'feeds/collisions__precinct.json', 'feeds/crashx__precinct.json', 'feeds/sirta__precinct.json',
  'feeds/homicides__precinct.json', 'feeds/homicides.json', 'feeds/crash_points.json',
  'feeds/crime__precinct.json', 'feeds/crimehd__precinct__all.json', 'feeds/hate.json', 'feeds/transit.json', 'feeds/involved.json'
];
const CDN_HOSTS = ['cdnjs.cloudflare.com', 'cdn.jsdelivr.net'];
const CDN_PRECACHE = ['https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js',
  'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js', 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css'];

self.addEventListener('install', e => {
  e.waitUntil((async () => {
    const c = await caches.open(CORE);
    // one at a time, failures ignored: a missing feed must not block installation
    await Promise.all(PRECACHE.map(u => c.add(new Request(u, { cache: 'reload' })).catch(() => {})));
    await Promise.all(CDN_PRECACHE.map(u => c.add(new Request(u, { mode: 'cors' })).catch(() => {})));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', e => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k !== CORE && k !== RUNTIME) await caches.delete(k);
    await self.clients.claim();
  })());
});

const cacheKey = req => new Request(req.url.split('#')[0]);

async function save(req, res) {
  if (!res || !res.ok) return;
  const key = cacheKey(req);
  // keep the core cache current too, so precached files don't go stale
  for (const name of [CORE, RUNTIME]) {
    const c = await caches.open(name);
    if (name === RUNTIME || await c.match(key)) await c.put(key, res.clone());
  }
}

async function fromCache(req) {
  const hit = await caches.match(cacheKey(req));
  if (hit) return hit;
  if (req.mode === 'navigate') return (await caches.match('index.html')) || caches.match('./');
  return undefined;
}

// Tell the page whether it is looking at saved data (drives the offline banner; navigator.onLine is unreliable).
async function notify(e, offline) {
  const id = e.clientId || e.resultingClientId;
  const c = id && await self.clients.get(id);
  if (c) c.postMessage({ type: 'net', offline });
}

async function networkFirst(e) {
  const req = e.request;
  const net = fetch(req).then(async res => { await save(req, res.clone()); notify(e, false); return res; });
  e.waitUntil(net.catch(() => {}));            // let a slow response finish refreshing the cache
  const timeout = new Promise(r => setTimeout(r, TIMEOUT_MS, 'timeout'));
  try {
    const first = await Promise.race([net, timeout]);
    if (first !== 'timeout') return first;
    const cached = await fromCache(req);
    if (cached) { notify(e, true); return cached; }
    return await net;                          // nothing saved yet: keep waiting for the network
  } catch (err) {
    const cached = await fromCache(req);
    if (cached) { notify(e, true); return cached; }
    throw err;
  }
}

async function cacheFirst(req) {
  const hit = await caches.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok) (await caches.open(RUNTIME)).put(req, res.clone());
  return res;
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin === self.location.origin) e.respondWith(networkFirst(e));
  else if (CDN_HOSTS.includes(url.hostname)) e.respondWith(cacheFirst(req));
});

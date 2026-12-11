/* 漫剧雷达 · 应用外壳缓存
   规则只有两条：
   1. data.json 永远走网络，不缓存 —— 宁可打不开，也不给旧数据。
   2. 外壳（HTML / 图标 / 纹理）网络优先，失败回落缓存 —— 断网至少能打开看到上一次的数据。
   版本号一改，旧缓存会在下次激活时被清掉。 */
const CACHE = 'manju-shell-v1';
const SHELL = [
  './',
  './index.html',
  './manifest.json',
  './icon-192.png',
  './assets/img/paper.webp'
];

self.addEventListener('install', function(e){
  e.waitUntil(
    caches.open(CACHE)
      .then(function(c){ return c.addAll(SHELL).catch(function(){ /* 单个失败不影响安装 */ }); })
      .then(function(){ return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function(e){
  e.waitUntil(
    caches.keys()
      .then(function(keys){
        return Promise.all(keys.filter(function(k){ return k !== CACHE; })
          .map(function(k){ return caches.delete(k); }));
      })
      .then(function(){ return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function(e){
  const req = e.request;
  if (req.method !== 'GET') return;

  let url;
  try { url = new URL(req.url); } catch (err) { return; }
  if (url.origin !== self.location.origin) return;   // 外链交给浏览器

  // 数据不缓存，也不做任何离线兜底
  if (/\/data\.json$/i.test(url.pathname)) {
    e.respondWith(fetch(req, { cache: 'no-store' }));
    return;
  }

  if (req.mode === 'navigate' || /\.(html|css|js|json|png|webp|jpg|svg)$/i.test(url.pathname)) {
    e.respondWith(
      fetch(req)
        .then(function(res){
          if (res && res.ok){
            const copy = res.clone();
            caches.open(CACHE).then(function(c){ c.put(req, copy); }).catch(function(){});
          }
          return res;
        })
        .catch(function(){
          return caches.match(req).then(function(hit){
            return hit || caches.match('./index.html');
          });
        })
    );
  }
});

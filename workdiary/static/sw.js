// Work Diary service worker: shows push notifications and lets the site be installed as an app.
// Deliberately no offline cache: diary pages are private and must never linger on a shared device.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = { title: 'Work Diary', body: e.data ? e.data.text() : '' }; }
  e.waitUntil(self.registration.showNotification(d.title || 'Work Diary', {
    body: d.body || '',
    icon: '/static/icons/icon-192.png',
    badge: '/static/icons/badge-72.png',
    data: { url: d.url || '/' },
  }));
});

// Clicking a notification opens (or focuses) Work Diary on the page it points to.
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || '/', self.location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(list => {
    for (const w of list) {
      if (w.url.startsWith(self.location.origin) && 'focus' in w) return w.focus().then(c => c.navigate ? c.navigate(url) : c);
    }
    return self.clients.openWindow(url);
  }));
});

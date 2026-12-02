// Фоновый помощник панели: показывает уведомления о бронях, даже когда панель закрыта.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = { body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(d.title || "Заявки CrazyDrift", {
    body: d.body || "", icon: "/static/icon-192.png", badge: "/static/icon-192.png", tag: d.tag || undefined, data: { url: d.url || "/" },
  }));
});
// нажали на уведомление — открыть панель (или вернуться в уже открытую)
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((list) => {
    for (const c of list) if ("focus" in c) return c.focus();
    return self.clients.openWindow(e.notification.data?.url || "/");
  }));
});

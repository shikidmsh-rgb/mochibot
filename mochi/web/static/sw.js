/* MochiBot Companion PWA Service Worker — Native Web Push (iOS 16.4+ / Desktop) */
"use strict";

const BASE_PATH = "__BASE_PATH__";
const APP_NAME = "__APP_NAME__";

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", event => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", event => {
  let payload = {
    title: APP_NAME,
    body: "发来了一条新消息",
    url: `${BASE_PATH}#chat`,
    icon: `${BASE_PATH}/assets/icon-192.png`,
  };
  if (event.data) {
    try {
      const parsed = event.data.json();
      if (parsed && typeof parsed === "object") {
        payload = { ...payload, ...parsed };
      }
    } catch (_) {
      try {
        const txt = event.data.text();
        if (txt) payload.body = txt;
      } catch (_) {}
    }
  }

  const title = String(payload.title || APP_NAME);
  const body = String(payload.body || "发来了一条新消息");
  const targetUrl = String(payload.url || `${BASE_PATH}#chat`);
  const iconUrl = new URL(payload.icon || `${BASE_PATH}/assets/icon-192.png`, self.location.origin).href;

  // Keep NotificationOptions minimal for iOS Safari WebKit compatibility.
  const options = {
    body,
    icon: iconUrl,
    data: { url: targetUrl },
  };

  event.waitUntil(
    self.registration
      .showNotification(title, options)
      .catch(() => self.registration.showNotification(title, { body, data: { url: targetUrl } }))
      .then(() => {
        try {
          if (self.navigator && typeof self.navigator.setAppBadge === "function") {
            return self.navigator.setAppBadge(1).catch(() => {});
          }
        } catch (_) {}
        return undefined;
      })
  );
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || `${BASE_PATH}#chat`;
  event.waitUntil(
    Promise.resolve()
      .then(() => {
        try {
          if (self.navigator && typeof self.navigator.clearAppBadge === "function") {
            return self.navigator.clearAppBadge().catch(() => {});
          }
        } catch (_) {}
        return undefined;
      })
      .then(() => self.clients.matchAll({ type: "window", includeUncontrolled: true }))
      .then(clientList => {
        for (const client of clientList) {
          if (client.url && client.url.includes(BASE_PATH)) {
            try {
              client.postMessage({ type: "open_chat", url: targetUrl });
            } catch (_) {}
            if ("focus" in client) return client.focus();
          }
        }
        if (self.clients.openWindow) {
          return self.clients.openWindow(targetUrl);
        }
        return undefined;
      })
  );
});

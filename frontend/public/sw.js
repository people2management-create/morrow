self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch {
    payload = {};
  }

  const title = typeof payload.title === "string" && payload.title.trim()
    ? payload.title.trim().slice(0, 80)
    : "morrow";
  // A tag replaces an earlier notification of the same kind on the device, so the
  // server-side dedupe also holds when several pushes arrive close together.
  const tag = typeof payload.tag === "string" && payload.tag.trim()
    ? payload.tag.trim().slice(0, 64)
    : undefined;

  event.waitUntil(self.registration.showNotification(title, {
    body: "새 알림이 도착했습니다. 앱에서 확인해 주세요.",
    icon: "/icons/icon-192.png",
    badge: "/icons/icon-192.png",
    tag,
    data: { url: "/" },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl = new URL("/", self.location.origin).href;

  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
    const appClient = clients.find((client) => {
      try {
        return new URL(client.url).origin === self.location.origin;
      } catch {
        return false;
      }
    });

    if (appClient) {
      return appClient.navigate(targetUrl).then((focusedClient) => (focusedClient || appClient).focus());
    }
    return self.clients.openWindow(targetUrl);
  }));
});

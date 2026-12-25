/* AirWise Service Worker for Web Push Notifications */

self.addEventListener("push", (event) => {
    let payload = {};
    if (event.data) {
        try {
            payload = event.data.json();
        } catch (err) {
            payload = { body: event.data.text() };
        }
    }
    const title = payload.title || "AirWise Air Quality Update";
    const options = {
        body: payload.body || "Air quality conditions have changed in your monitored city.",
        tag: payload.tag || "airwise-aqi-alert",
        data: { url: payload.url || "/" }
    };
    event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", (event) => {
    event.notification.close();
    const targetUrl = (event.notification.data && event.notification.data.url) || "/";
    event.waitUntil(
        clients.matchAll({ type: "window", includeUncontrolled: true }).then((windowClients) => {
            for (const client of windowClients) {
                if (client.url.includes(targetUrl) && "focus" in client) {
                    return client.focus();
                }
            }
            if (clients.openWindow) {
                return clients.openWindow(targetUrl);
            }
            return null;
        })
    );
});

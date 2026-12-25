/* Shared browser notification permission, push subscription, and alert history UI */
(function () {
    const statusEl = document.getElementById("browserPermissionStatus");
    const btnEl = document.getElementById("enableBrowserNotificationsBtn");
    const testBtnEl = document.getElementById("sendTestNotificationBtn");
    const feedbackEl = document.getElementById("browserPermissionFeedback");
    const alertsContainer = document.getElementById("alertHistoryList");

    function urlBase64ToUint8Array(base64String) {
        const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
        const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
        const rawData = window.atob(base64);
        const outputArray = new Uint8Array(rawData.length);
        for (let i = 0; i < rawData.length; ++i) {
            outputArray[i] = rawData.charCodeAt(i);
        }
        return outputArray;
    }

    function renderPermissionStatus() {
        if (!statusEl || !btnEl) return;
        if (!("Notification" in window)) {
            statusEl.textContent = "Unsupported in this browser";
            statusEl.className = "permission-pill permission-unsupported";
            btnEl.disabled = true;
            return;
        }
        const perm = Notification.permission;
        if (perm === "granted") {
            statusEl.textContent = "Granted";
            statusEl.className = "permission-pill permission-granted";
            btnEl.disabled = true;
            btnEl.textContent = "Browser Notifications Enabled";
        } else if (perm === "denied") {
            statusEl.textContent = "Blocked (Denied)";
            statusEl.className = "permission-pill permission-denied";
            btnEl.disabled = false;
        } else {
            statusEl.textContent = "Not yet requested";
            statusEl.className = "permission-pill permission-default";
            btnEl.disabled = false;
        }
    }

    async function registerPushSubscription() {
        if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
            return "Browser notification permission granted.";
        }
        try {
            const registration = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
            const vapidResp = await fetch("/api/push/vapid-public-key");
            if (!vapidResp.ok) return "Browser notification permission granted.";
            const vapidData = await vapidResp.json();
            if (!vapidData.configured || !vapidData.public_key) {
                return "Browser notification permission granted. (Server VAPID key not configured yet for background push.)";
            }

            let subscription = await registration.pushManager.getSubscription();
            if (!subscription) {
                subscription = await registration.pushManager.subscribe({
                    userVisibleOnly: true,
                    applicationServerKey: urlBase64ToUint8Array(vapidData.public_key),
                });
            }

            const csrfResp = await fetch("/api/csrf-token");
            const csrfData = await csrfResp.json();
            const saveResp = await fetch("/api/subscriptions", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfData.csrf_token,
                },
                body: JSON.stringify(subscription.toJSON()),
            });
            if (saveResp.ok) {
                return "Browser push notifications enabled and subscription saved.";
            }
            return "Browser permission granted, but subscription could not be saved.";
        } catch (err) {
            return "Browser notification permission granted.";
        }
    }

    if (btnEl) {
        btnEl.addEventListener("click", async () => {
            if (!("Notification" in window)) {
                if (feedbackEl) feedbackEl.textContent = "Browser notifications are not supported in this browser.";
                return;
            }
            if (Notification.permission === "denied") {
                if (feedbackEl) {
                    feedbackEl.textContent = "Notifications are currently blocked in your browser site settings. Allow notifications there and reload this page.";
                }
                renderPermissionStatus();
                return;
            }
            try {
                const result = await Notification.requestPermission();
                renderPermissionStatus();
                if (result === "granted") {
                    const msg = await registerPushSubscription();
                    if (feedbackEl) feedbackEl.textContent = `${msg} Remember to save your preferences.`;
                } else if (result === "denied") {
                    if (feedbackEl) feedbackEl.textContent = "Browser notification permission was denied.";
                } else {
                    if (feedbackEl) feedbackEl.textContent = "Permission prompt was dismissed.";
                }
            } catch (err) {
                if (feedbackEl) feedbackEl.textContent = "Could not request browser notification permission.";
            }
        });
    }

    async function loadAlertHistory() {
        if (!alertsContainer) return;
        try {
            const resp = await fetch("/api/alerts?limit=10");
            if (!resp.ok) {
                alertsContainer.textContent = "Could not load alert history.";
                return;
            }
            const data = await resp.json();
            const alerts = data.alerts || [];
            if (!alerts.length) {
                alertsContainer.textContent = "No alerts recorded yet.";
                return;
            }
            alertsContainer.replaceChildren(
                ...alerts.map((item) => {
                    const row = document.createElement("div");
                    row.className = "alert-history-item";

                    const head = document.createElement("div");
                    head.className = "alert-history-head";
                    const title = document.createElement("strong");
                    title.textContent = `${item.city} · ${item.aqi !== null ? item.aqi + " AQI" : item.category}`;
                    const date = document.createElement("span");
                    date.textContent = new Date(item.created_at).toLocaleString();
                    head.append(title, date);

                    const msg = document.createElement("p");
                    msg.textContent = item.message;
                    row.append(head, msg);
                    return row;
                })
            );
        } catch (err) {
            alertsContainer.textContent = "Could not load alert history.";
        }
    }

    if (testBtnEl) {
        testBtnEl.addEventListener("click", async () => {
            if (!("Notification" in window)) {
                if (feedbackEl) feedbackEl.textContent = "Browser notifications are not supported in this browser.";
                return;
            }
            let permission = Notification.permission;
            if (permission === "default") {
                try {
                    permission = await Notification.requestPermission();
                    renderPermissionStatus();
                } catch (err) {
                    if (feedbackEl) feedbackEl.textContent = "Could not request notification permission.";
                    return;
                }
            }
            if (permission !== "granted") {
                if (feedbackEl) {
                    feedbackEl.textContent = "Notifications are blocked in your browser site settings. Allow them and try again.";
                }
                renderPermissionStatus();
                return;
            }

            const title = "🌿 AirWise Test Notification";
            const options = {
                body: "Notifications are working! AirWise will alert you here when air quality changes.",
                tag: "airwise-test-notification",
            };

            try {
                if ("serviceWorker" in navigator) {
                    const reg = await navigator.serviceWorker.getRegistration("/");
                    if (reg && typeof reg.showNotification === "function") {
                        await reg.showNotification(title, options);
                        if (feedbackEl) feedbackEl.textContent = "Test notification sent!";
                        return;
                    }
                }
                const notif = new Notification(title, options);
                notif.onclick = () => {
                    window.focus();
                    notif.close();
                };
                if (feedbackEl) feedbackEl.textContent = "Test notification sent!";
            } catch (err) {
                if (feedbackEl) feedbackEl.textContent = `Could not display notification (${err.message}).`;
            }
        });
    }

    // Read current permission passively on load; never auto-request permission.
    renderPermissionStatus();
    loadAlertHistory();
})();

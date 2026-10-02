package cz.filip.pcwaker;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.net.ConnectivityManager;
import android.net.Network;
import android.os.Build;
import android.os.IBinder;
import android.webkit.CookieManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * Keeps one long-poll open on the Pi's /api/events and shows each event as a notification.
 *
 * It uses the WebView's login cookie, so logging in inside the app is all the setup it needs.
 * Android only lets an app hold a connection open in the background as a foreground service,
 * which is why a quiet "listening" notification is always present (its channel can be hidden in
 * the system settings). The Pi decides what is delivered: mute, quiet hours and "only when away"
 * are all applied there. Events that arrive while the tunnel is down are fetched on reconnect.
 */
public class NotifyService extends Service {
    static final String EVENTS = "http://" + MainActivity.HOST + "/api/events";
    static final String CH_LISTEN = "listen", CH_ALERTS = "alerts", CH_QUIET = "quiet";
    static final int LISTEN_ID = 1;
    static final String ACTION_RUN = "cz.filip.pcwaker.RUN";   // a notification button was tapped
    static final int WAIT_S = 240;          // how long the Pi holds each request open
    static final long MAX_BACKOFF_MS = 120_000;

    SharedPreferences prefs;
    NotificationManager nm;
    Thread worker;
    volatile boolean running;
    volatile HttpURLConnection current;
    final Object wakeUp = new Object();
    String shownStatus = "";
    ConnectivityManager.NetworkCallback netCallback;

    /** Starts the service; safe to call repeatedly. */
    static void start(Context c) {
        try {
            c.startForegroundService(new Intent(c, NotifyService.class));
        } catch (RuntimeException e) {
            // Not allowed from the background right now (Android 12+); the next app start retries.
        }
    }

    /** Restarts the listener after a reboot or an app update. */
    public static class Starter extends BroadcastReceiver {
        @Override
        public void onReceive(Context c, Intent i) {
            start(c);
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        prefs = getSharedPreferences("notify", MODE_PRIVATE);
        nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel(CH_LISTEN, "Listening for the Pi",
                NotificationManager.IMPORTANCE_MIN));
        nm.createNotificationChannel(new NotificationChannel(CH_ALERTS, "PC and Claude alerts",
                NotificationManager.IMPORTANCE_HIGH));
        NotificationChannel quiet = new NotificationChannel(CH_QUIET, "Quiet hours",
                NotificationManager.IMPORTANCE_LOW);
        quiet.setDescription("Alerts that arrive during the quiet hours set on the page");
        nm.createNotificationChannel(quiet);
        Notification n = listening("Connecting to the Pi…");
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(LISTEN_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
        } else {
            startForeground(LISTEN_ID, n);
        }
        // When the network changes (VPN up, Wi-Fi <-> mobile), drop the old connection and retry at once.
        netCallback = new ConnectivityManager.NetworkCallback() {
            @Override
            public void onAvailable(Network network) {
                kick();
            }
        };
        getSystemService(ConnectivityManager.class).registerDefaultNetworkCallback(netCallback);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_RUN.equals(intent.getAction())) {
            String path = intent.getStringExtra("post"), body = intent.getStringExtra("body");
            int id = intent.getIntExtra("notif", 0);
            new Thread(() -> runAction(path, body, id), "pc-waker-action").start();
        }
        if (worker == null) {
            running = true;
            worker = new Thread(this::loop, "pc-waker-events");
            worker.start();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        kick();
        try {
            getSystemService(ConnectivityManager.class).unregisterNetworkCallback(netCallback);
        } catch (RuntimeException ignored) { }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    // ------------------------------------------------------------------ polling

    void loop() {
        long backoff = 5_000;
        while (running) {
            String cookie = CookieManager.getInstance().getCookie(MainActivity.PAGE);
            if (cookie == null || !cookie.contains("pcw_session=")) {
                status("Log in to PC Waker to get notifications");
                pause(60_000);
                continue;
            }
            long since = prefs.getLong("since", -1);
            String url = since < 0 ? EVENTS : EVENTS + "?since=" + since + "&wait=" + WAIT_S;
            HttpURLConnection c = null;
            try {
                c = (HttpURLConnection) new URL(url).openConnection();
                c.setConnectTimeout(10_000);
                c.setReadTimeout((WAIT_S + 30) * 1000);
                c.setUseCaches(false);
                c.setRequestProperty("Cookie", cookie);
                current = c;
                int code = c.getResponseCode();
                if (code == 401) {
                    status("Logged out: open PC Waker and log in again");
                    pause(300_000);
                    continue;
                }
                if (code != 200) throw new IOException("HTTP " + code);
                JSONObject body = new JSONObject(read(c.getInputStream()));
                status("Connected to the Pi");
                JSONArray events = body.getJSONArray("events");
                for (int i = 0; i < events.length(); i++) show(events.getJSONObject(i));
                prefs.edit().putLong("since", body.getLong("last")).apply();
                backoff = 5_000;
            } catch (Exception e) {
                if (!running) break;
                status("Can't reach the Pi (is the VPN on?). Retrying…");
                pause(backoff);
                backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
            } finally {
                current = null;
                if (c != null) c.disconnect();
            }
        }
    }

    /** Wake the loop now: abort the open request and skip any back-off sleep. */
    void kick() {
        HttpURLConnection c = current;
        if (c != null) new Thread(c::disconnect).start();   // disconnect() may block; not on the main thread
        synchronized (wakeUp) { wakeUp.notifyAll(); }
    }

    void pause(long ms) {
        synchronized (wakeUp) {
            try { wakeUp.wait(ms); } catch (InterruptedException ignored) { }
        }
    }

    static String read(InputStream in) throws IOException {
        try (InputStream s = in) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            for (int n; (n = s.read(buf)) > 0; ) out.write(buf, 0, n);
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    // ------------------------------------------------------------------ notifications

    void show(JSONObject e) {
        String title = e.optString("title", "PC Waker");
        String text = e.optString("body", "");
        // One notification per topic (e.g. per Claude session): a newer event replaces the older one.
        int id = 1000 + (e.optString("group", title).hashCode() & 0x3fffffff);
        if ("cancel".equals(e.optString("kind"))) {   // e.g. a sleep warning that no longer applies
            nm.cancel(id);
            return;
        }
        Intent open = new Intent(this, MainActivity.class)
                .setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP)
                .putExtra("open", e.optString("open", ""));
        PendingIntent tap = PendingIntent.getActivity(this, id, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = new Notification.Builder(this, e.optBoolean("quiet") ? CH_QUIET : CH_ALERTS)
                .setSmallIcon(R.drawable.ic_notify)
                .setContentTitle(title)
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setWhen((long) (e.optDouble("at", System.currentTimeMillis() / 1000.0) * 1000))
                .setShowWhen(true)
                .setContentIntent(tap)
                .setAutoCancel(true);
        JSONArray actions = e.optJSONArray("actions");
        for (int i = 0; actions != null && i < actions.length(); i++) {
            JSONObject a = actions.optJSONObject(i);
            if (a == null || !a.optString("post").startsWith("/api/")) continue;
            Intent run = new Intent(this, NotifyService.class).setAction(ACTION_RUN)
                    .putExtra("post", a.optString("post"))
                    .putExtra("body", String.valueOf(a.optJSONObject("body")))
                    .putExtra("notif", id);
            PendingIntent pi = PendingIntent.getForegroundService(this, id * 4 + i, run,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            b.addAction(new Notification.Action.Builder(null, a.optString("label", "OK"), pi).build());
        }
        nm.notify(id, b.build());
    }

    /** POST a notification button's request to the Pi, the same way the page does. */
    void runAction(String path, String body, int notifId) {
        String cookie = CookieManager.getInstance().getCookie(MainActivity.PAGE);
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL("http://" + MainActivity.HOST + path).openConnection();
            c.setConnectTimeout(10_000);
            c.setReadTimeout(15_000);
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Cookie", cookie == null ? "" : cookie);
            c.setRequestProperty("X-Requested-With", "pc-waker");
            c.setRequestProperty("Content-Type", "application/json");
            try (OutputStream out = c.getOutputStream()) {
                out.write((body == null || "null".equals(body) ? "{}" : body).getBytes(StandardCharsets.UTF_8));
            }
            int code = c.getResponseCode();
            if (code != 200) throw new IOException("HTTP " + code);
            nm.cancel(notifId);   // the Pi sends a short confirmation in its place
        } catch (Exception ex) {
            nm.notify(notifId, new Notification.Builder(this, CH_ALERTS)
                    .setSmallIcon(R.drawable.ic_notify)
                    .setContentTitle("That didn't work")
                    .setContentText("Couldn't reach the Pi (" + ex.getMessage() + "). Open PC Waker and try there.")
                    .setAutoCancel(true)
                    .build());
        } finally {
            if (c != null) c.disconnect();
        }
    }

    Notification listening(String text) {
        PendingIntent tap = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this, CH_LISTEN)
                .setSmallIcon(R.drawable.ic_notify)
                .setContentTitle("PC Waker")
                .setContentText(text)
                .setContentIntent(tap)
                .setOngoing(true)
                .build();
    }

    void status(String text) {
        if (text.equals(shownStatus)) return;
        shownStatus = text;
        nm.notify(LISTEN_ID, listening(text));
    }
}

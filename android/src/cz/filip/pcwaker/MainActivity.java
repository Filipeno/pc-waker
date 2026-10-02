package cz.filip.pcwaker;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Insets;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.CookieManager;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import org.json.JSONObject;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * PC Waker: the pc-waker page from the Raspberry Pi in a WebView.
 *
 * If the Pi can't be reached (you're away from home and the tunnel is off), it asks the official
 * WireGuard app to bring your tunnel up. It never takes a tunnel down: on Android 8+ WireGuard can't
 * start it again from the background unless it is exempt from battery optimisation. If the quiet
 * request doesn't work, it opens WireGuard (a foreground app may start its tunnel), asks again and
 * comes back. The tunnel is left running. While the app is open it re-checks every 20 s and
 * reconnects the same way if the Pi stops answering.
 * WireGuard must allow this: WireGuard > Settings > Advanced > "Allow remote control apps".
 */
public class MainActivity extends Activity {
    static final String HOST = "192.168.3.4:8765";
    static final String PAGE = "http://" + HOST + "/";
    static final String PROBE = "http://" + HOST + "/manifest.webmanifest";   // public, tiny
    static final String WG_PACKAGE = "com.wireguard.android";
    static final String WG_PERMISSION = "com.wireguard.android.permission.CONTROL_TUNNELS";
    static final String WG_TUNNEL_UP = "com.wireguard.android.action.SET_TUNNEL_UP";
    static final int VPN_WAIT_SECONDS = 15;     // how long to wait for the Pi after asking WireGuard
    static final long WATCH_MS = 20_000;        // foreground re-check interval
    static final int BG = Color.rgb(11, 13, 16);

    final Handler ui = new Handler(Looper.getMainLooper());
    final ExecutorService bg = Executors.newSingleThreadExecutor();
    SharedPreferences prefs;
    FrameLayout root;
    WebView web;
    LinearLayout overlay;
    ProgressBar spinner;
    TextView message;
    LinearLayout buttons;
    boolean pageLoaded = false;
    boolean connecting = false;
    boolean resumed = false;
    int missedChecks = 0;
    String pendingHash = null;      // "#s=<session>" from a tapped notification, shown once the page is up
    boolean notifySetupDone = false;
    Updater updater;

    // While the app is in front: if the Pi stops answering twice in a row, reconnect.
    final Runnable watch = new Runnable() {
        @Override
        public void run() {
            if (!resumed) return;
            if (pageLoaded && !connecting) {
                bg.execute(() -> {
                    boolean ok = reachable();
                    ui.post(() -> {
                        missedChecks = ok ? 0 : missedChecks + 1;
                        if (missedChecks >= 2 && pageLoaded && !connecting) {
                            missedChecks = 0;
                            pageLoaded = false;
                            connect();
                        }
                    });
                });
            }
            ui.postDelayed(this, WATCH_MS);
        }
    };

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences("settings", MODE_PRIVATE);
        updater = new Updater(this);

        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        // Android 15 draws apps edge to edge: keep content clear of the status and navigation bars.
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            if (Build.VERSION.SDK_INT >= 30) {
                Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.ime());
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom);
            } else {
                v.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                        insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            }
            return insets;
        });

        web = new WebView(this);
        web.setBackgroundColor(BG);
        WebSettings ws = web.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setUserAgentString(ws.getUserAgentString() + " PCWakerApp/1");
        CookieManager.getInstance().setAcceptCookie(true);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl();
                if (HOST.equals(u.getAuthority())) return false;       // our page: stay in the app
                startActivity(new Intent(Intent.ACTION_VIEW, u));       // anything else: browser
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) {
                    pageLoaded = false;
                    connect();
                }
            }
        });
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));

        overlay = new LinearLayout(this);
        overlay.setOrientation(LinearLayout.VERTICAL);
        overlay.setGravity(Gravity.CENTER);
        overlay.setBackgroundColor(BG);
        int pad = dp(28);
        overlay.setPadding(pad, pad, pad, pad);
        spinner = new ProgressBar(this);
        overlay.addView(spinner);
        message = new TextView(this);
        message.setTextColor(Color.rgb(230, 232, 235));
        message.setTextSize(TypedValue.COMPLEX_UNIT_SP, 17);
        message.setGravity(Gravity.START);
        message.setPadding(0, dp(20), 0, dp(20));
        overlay.addView(message);
        buttons = new LinearLayout(this);
        buttons.setOrientation(LinearLayout.VERTICAL);
        buttons.setGravity(Gravity.CENTER);
        overlay.addView(buttons);
        root.addView(overlay, new FrameLayout.LayoutParams(-1, -1));

        setContentView(root);
        pendingHash = hashFrom(getIntent());
        connect();
        new Thread(updater::check).start();   // GitHub, not the Pi: works before the tunnel is up
    }

    // A tapped notification: open the page on the matching card.
    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (Updater.ACTION_STATUS.equals(intent.getAction())) { updater.onStatus(intent); return; }
        String hash = hashFrom(intent);
        if (hash == null) return;
        if (pageLoaded && overlay.getVisibility() != View.VISIBLE) {
            web.evaluateJavascript("location.hash = " + JSONObject.quote(hash), null);
        } else {
            pendingHash = hash;   // openPage() uses it once the Pi is reachable
        }
    }

    static String hashFrom(Intent i) {
        String h = i == null ? null : i.getStringExtra("open");
        return h != null && h.matches("#[\\w=-]+") ? h : null;
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        ui.removeCallbacks(watch);
        ui.postDelayed(watch, WATCH_MS);
        updater.onResume();
        // Coming back after a while: the VPN may have dropped. Check quietly, reconnect if needed.
        if (pageLoaded && !connecting) {
            bg.execute(() -> {
                if (!reachable()) ui.post(() -> { pageLoaded = false; connect(); });
            });
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        resumed = false;
        ui.removeCallbacks(watch);
        CookieManager.getInstance().flush();   // keep the login across app restarts
    }

    @Override
    public void onBackPressed() {
        if (overlay.getVisibility() != View.VISIBLE && web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    // ------------------------------------------------------------------ connecting

    void connect() {
        if (connecting) return;
        connecting = true;
        showProgress(pageLoaded ? "Reconnecting…" : "Connecting to the Pi…");
        bg.execute(() -> {
            if (reachable()) { ui.post(this::openPage); return; }

            // Not at home (or the Pi is down): bring up the WireGuard tunnel.
            String tunnel = prefs.getString("tunnel", "");
            if (!wireGuardInstalled()) {
                fail("Can't reach the Pi, and the WireGuard app isn't installed.", false);
                return;
            }
            if (tunnel.isEmpty()) { ui.post(() -> { connecting = false; askTunnelName(); }); return; }
            if (checkSelfPermission(WG_PERMISSION) != PackageManager.PERMISSION_GRANTED) {
                ui.post(() -> { connecting = false; requestPermissions(new String[]{WG_PERMISSION}, 1); });
                return;
            }
            // Only ever "up", never "down": WireGuard can stop a tunnel from the background but, on
            // Android 8+, can't start one again (its VpnService may not be started from the background).
            // 1. Ask quietly. This works when WireGuard is exempt from battery optimisation, or when its
            //    service is still running.
            ui.post(() -> showProgress("Starting WireGuard tunnel \"" + tunnel + "\"…"));
            wg(WG_TUNNEL_UP, tunnel);
            if (waitForPi(wireGuardUnrestricted() ? VPN_WAIT_SECONDS : 5)) { ui.post(this::openPage); return; }
            // 2. Bring WireGuard to the front, where Android lets it start the tunnel, ask again,
            //    then come back here.
            ui.post(() -> {
                showProgress("Opening WireGuard to start \"" + tunnel + "\"…");
                Intent open = getPackageManager().getLaunchIntentForPackage(WG_PACKAGE);
                if (open != null) startActivity(open);
            });
            sleep(1500);
            wg(WG_TUNNEL_UP, tunnel);
            if (waitForPi(VPN_WAIT_SECONDS)) {
                ui.post(() -> {
                    startActivity(new Intent(this, MainActivity.class)
                            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_REORDER_TO_FRONT));
                    openPage();
                });
                return;
            }
            fail("Asked WireGuard to start \"" + tunnel + "\", but the Pi still doesn't answer.\n\n"
                    + "1. Easiest: turn \"" + tunnel + "\" on in WireGuard yourself. To keep it on for good: "
                    + "Android Settings > VPN > WireGuard > Always-on VPN.\n"
                    + "2. Let WireGuard run in the background: Settings > Apps > WireGuard > Battery > "
                    + "Unrestricted. Otherwise Android won't let it start a tunnel when PC Waker asks.\n"
                    + "3. If the tunnel only covers some apps: edit \"" + tunnel + "\" in WireGuard > "
                    + "Applications and include PC Waker.\n"
                    + "4. WireGuard > Settings > Advanced > \"Allow remote control apps\" must be on, and the "
                    + "tunnel name must match exactly.", true);
        });
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        boolean granted = results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED;
        if (code == 2) { askBatteryExemption(); return; }   // notifications: works either way, just silent if denied
        if (granted) connect();
        else fail("PC Waker needs permission to control WireGuard tunnels to connect from outside home.", true);
    }

    void openPage() {
        connecting = false;
        missedChecks = 0;
        if (pendingHash != null) web.loadUrl(PAGE + pendingHash);
        else if (pageLoaded) web.reload();
        else web.loadUrl(PAGE);
        pendingHash = null;
        pageLoaded = true;
        overlay.setVisibility(View.GONE);
        setUpNotifications();
    }

    // ------------------------------------------------------------------ notifications

    /** Once per app start: notification permission, the listener service, and (once ever) the battery exemption. */
    void setUpNotifications() {
        if (notifySetupDone) return;
        notifySetupDone = true;
        NotifyService.start(this);
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED
                && !prefs.getBoolean("askedNotify", false)) {
            prefs.edit().putBoolean("askedNotify", true).apply();
            requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 2);
        } else {
            askBatteryExemption();
        }
    }

    /** Doze cuts idle connections of apps that aren't exempt, which would delay notifications by hours. */
    void askBatteryExemption() {
        PowerManager pm = getSystemService(PowerManager.class);
        if (pm.isIgnoringBatteryOptimizations(getPackageName()) || prefs.getBoolean("askedBattery", false)) return;
        prefs.edit().putBoolean("askedBattery", true).apply();
        new AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setTitle("Notifications on time")
                .setMessage("PC Waker keeps one quiet connection to your Pi to receive notifications. "
                        + "Allow it to run in the background, or Android's battery saver will delay them "
                        + "until you next unlock the phone.")
                .setPositiveButton("Allow", (d, w) -> {
                    try {
                        startActivity(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                                Uri.parse("package:" + getPackageName())));
                    } catch (RuntimeException ignored) { }
                })
                .setNegativeButton("Not now", null)
                .show();
    }

    void wg(String action, String tunnel) {
        sendBroadcast(new Intent(action).setPackage(WG_PACKAGE).putExtra("tunnel", tunnel));
    }

    boolean reachable() {
        try {
            HttpURLConnection c = (HttpURLConnection) new URL(PROBE).openConnection();
            c.setConnectTimeout(1500);
            c.setReadTimeout(1500);
            c.setUseCaches(false);
            int code = c.getResponseCode();
            c.disconnect();
            return code == 200;
        } catch (Exception e) {
            return false;
        }
    }

    boolean waitForPi(int seconds) {
        for (int i = 0; i < seconds; i++) {
            sleep(1000);
            if (reachable()) return true;
        }
        return false;
    }

    /** WireGuard exempt from battery optimisation may start its tunnel from the background. */
    boolean wireGuardUnrestricted() {
        try {
            return getSystemService(PowerManager.class).isIgnoringBatteryOptimizations(WG_PACKAGE);
        } catch (RuntimeException e) {
            return false;
        }
    }

    boolean wireGuardInstalled() {
        try {
            getPackageManager().getPackageInfo(WG_PACKAGE, 0);
            return true;
        } catch (PackageManager.NameNotFoundException e) {
            return false;
        }
    }

    // ------------------------------------------------------------------ UI helpers

    void showProgress(String text) {
        overlay.setVisibility(View.VISIBLE);
        spinner.setVisibility(View.VISIBLE);
        message.setGravity(Gravity.CENTER);
        message.setText(text);
        buttons.removeAllViews();
    }

    void fail(String text, boolean offerTunnelSettings) {
        ui.post(() -> {
            connecting = false;
            overlay.setVisibility(View.VISIBLE);
            spinner.setVisibility(View.GONE);
            message.setGravity(Gravity.START);   // failure text can be a numbered checklist
            message.setText(text);
            buttons.removeAllViews();
            addButton("Try again", v -> connect());
            if (offerTunnelSettings) addButton("Change tunnel name", v -> askTunnelName());
            if (wireGuardInstalled()) {
                addButton("Open WireGuard", v -> {
                    Intent i = getPackageManager().getLaunchIntentForPackage(WG_PACKAGE);
                    if (i != null) startActivity(i);
                });
                if (!wireGuardUnrestricted()) {
                    addButton("WireGuard battery settings", v -> startActivity(new Intent(
                            Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + WG_PACKAGE))));
                }
            }
        });
    }

    void addButton(String label, View.OnClickListener onClick) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setOnClickListener(onClick);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(dp(240), -2);
        lp.topMargin = dp(8);
        buttons.addView(b, lp);
    }

    void askTunnelName() {
        EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT);
        input.setSingleLine(true);
        input.setText(prefs.getString("tunnel", ""));
        LinearLayout box = new LinearLayout(this);
        box.setPadding(dp(20), dp(8), dp(20), 0);
        box.addView(input, new LinearLayout.LayoutParams(-1, -2));
        new AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setTitle("WireGuard tunnel")
                .setMessage("Name of your home tunnel, exactly as it appears in the WireGuard app. "
                        + "Used only when you're away from home Wi-Fi.")
                .setView(box)
                .setCancelable(false)
                .setPositiveButton("Save", (d, w) -> {
                    prefs.edit().putString("tunnel", input.getText().toString().trim()).apply();
                    connect();
                })
                .setNegativeButton("Cancel", (d, w) -> fail("No tunnel set, so PC Waker only works on home Wi-Fi.", true))
                .show();
    }

    int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    static void sleep(long ms) {
        try { Thread.sleep(ms); } catch (InterruptedException ignored) { }
    }
}

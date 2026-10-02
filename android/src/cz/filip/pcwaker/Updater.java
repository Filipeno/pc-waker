package cz.filip.pcwaker;

import android.app.AlertDialog;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * Self-update from GitHub Releases. Once per app start it reads PC-Waker.json from the latest release;
 * if that versionCode is higher than the installed one, a small banner at the bottom offers the update
 * (it hides itself after a while; the next start asks again). "Update" downloads PC-Waker.apk from the
 * same release and hands it to Android's PackageInstaller, which shows the usual "update this app?"
 * confirmation. Android only accepts it when the APK is signed with the same key (android/release.keystore).
 * Publish with build.ps1 -Release <version>.
 */
class Updater {
    static final String RELEASE = "https://github.com/Filipeno/pc-waker/releases/latest/download/";
    static final String VERSION = RELEASE + "PC-Waker.json";
    static final String APK = RELEASE + "PC-Waker.apk";
    static final String ACTION_STATUS = "cz.filip.pcwaker.INSTALL_STATUS";     // PackageInstaller result
    static final long BANNER_MS = 12_000;

    final MainActivity a;
    JSONObject available;        // PC-Waker.json of a newer release, once found
    View banner;
    boolean waitingForPermission = false;
    boolean installing = false;

    Updater(MainActivity a) {
        this.a = a;
    }

    // ------------------------------------------------------------------ check

    /** Runs on its own thread. Quiet on any failure (offline, GitHub down): the next start tries again. */
    void check() {
        try {
            JSONObject info = new JSONObject(get(VERSION));
            if (info.getLong("versionCode") <= installedCode()) return;
            available = info;
            a.ui.post(this::showBanner);
        } catch (Exception ignored) {
        }
    }

    long installedCode() throws PackageManager.NameNotFoundException {
        PackageInfo p = a.getPackageManager().getPackageInfo(a.getPackageName(), 0);
        return Build.VERSION.SDK_INT >= 28 ? p.getLongVersionCode() : p.versionCode;
    }

    String installedName() {
        try {
            return a.getPackageManager().getPackageInfo(a.getPackageName(), 0).versionName;
        } catch (PackageManager.NameNotFoundException e) {
            return "?";
        }
    }

    /** "Update available" strip at the bottom of the screen: Update / dismiss. */
    void showBanner() {
        if (a.isFinishing() || installing || banner != null) return;
        LinearLayout box = new LinearLayout(a);
        box.setOrientation(LinearLayout.HORIZONTAL);
        box.setGravity(Gravity.CENTER_VERTICAL);
        box.setPadding(a.dp(16), a.dp(6), a.dp(6), a.dp(6));
        GradientDrawable bg = new GradientDrawable();
        bg.setColor(Color.rgb(32, 37, 44));
        bg.setCornerRadius(a.dp(14));
        box.setBackground(bg);
        box.setElevation(a.dp(6));

        TextView text = new TextView(a);
        text.setText("PC Waker " + available.optString("versionName") + " is available");
        text.setTextColor(Color.rgb(230, 232, 235));
        text.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        box.addView(text, new LinearLayout.LayoutParams(0, -2, 1));

        Button update = new Button(a, null, android.R.attr.borderlessButtonStyle);
        update.setText("Update");
        update.setTextColor(Color.rgb(110, 180, 255));
        update.setOnClickListener(v -> { hideBanner(); install(); });
        box.addView(update);

        Button close = new Button(a, null, android.R.attr.borderlessButtonStyle);
        close.setText("✕");
        close.setTextColor(Color.rgb(150, 155, 162));
        close.setMinWidth(0);
        close.setMinimumWidth(a.dp(44));
        close.setOnClickListener(v -> hideBanner());
        box.addView(close);

        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM);
        lp.setMargins(a.dp(12), 0, a.dp(12), a.dp(12));
        banner = box;
        a.root.addView(box, lp);
        box.setTranslationY(a.dp(120));
        box.animate().translationY(0).setDuration(250).start();
        a.ui.postDelayed(this::hideBanner, BANNER_MS);
    }

    void hideBanner() {
        View b = banner;
        if (b == null) return;
        banner = null;
        b.animate().translationY(a.dp(120)).setDuration(200).withEndAction(() -> a.root.removeView(b)).start();
    }

    // ------------------------------------------------------------------ install

    /** From the banner, or after returning from the "install unknown apps" setting. */
    void install() {
        if (installing) return;
        if (!a.getPackageManager().canRequestPackageInstalls()) {
            waitingForPermission = true;
            new AlertDialog.Builder(a, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                    .setTitle("Allow updates")
                    .setMessage("Android needs your OK once for PC Waker to install its own updates. "
                            + "Turn on \"Allow from this source\", then come back.")
                    .setPositiveButton("Open settings", (d, w) -> a.startActivity(new Intent(
                            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + a.getPackageName()))))
                    .setNegativeButton("Cancel", (d, w) -> waitingForPermission = false)
                    .show();
            return;
        }
        installing = true;
        Toast.makeText(a, "Downloading the update…", Toast.LENGTH_SHORT).show();
        a.bg.execute(this::downloadAndCommit);
    }

    /** Called from MainActivity.onResume: continue if the user just allowed installs. */
    void onResume() {
        if (waitingForPermission && a.getPackageManager().canRequestPackageInstalls()) {
            waitingForPermission = false;
            install();
        }
    }

    void downloadAndCommit() {
        PackageInstaller pi = a.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params =
                new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        params.setAppPackageName(a.getPackageName());
        // Once PC Waker installed itself, later updates may go through without the confirmation screen.
        if (Build.VERSION.SDK_INT >= 31) {
            params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
        }
        int id = -1;
        HttpURLConnection c = null;
        try {
            id = pi.createSession(params);
            c = open(APK);
            if (c.getResponseCode() != 200) throw new IOException("HTTP " + c.getResponseCode());
            long size = c.getContentLengthLong();
            try (PackageInstaller.Session s = pi.openSession(id)) {
                try (InputStream in = c.getInputStream(); OutputStream out = s.openWrite("PC-Waker.apk", 0, size)) {
                    byte[] buf = new byte[65536];
                    for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
                    s.fsync(out);
                }
                // The result comes back to MainActivity (singleTask) as onNewIntent(ACTION_STATUS).
                Intent status = new Intent(a, MainActivity.class).setAction(ACTION_STATUS);
                int flags = PendingIntent.FLAG_UPDATE_CURRENT
                        | (Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
                s.commit(PendingIntent.getActivity(a, id, status, flags).getIntentSender());
            }
        } catch (Exception e) {
            if (id != -1) {
                try { pi.abandonSession(id); } catch (RuntimeException ignored) { }
            }
            a.ui.post(() -> failed("Download failed: " + e.getMessage()));
        } finally {
            if (c != null) c.disconnect();
        }
    }

    /** PackageInstaller reports back here. Success kills and replaces this process, so it's rarely seen. */
    void onStatus(Intent i) {
        int status = i.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            Intent confirm = i.getParcelableExtra(Intent.EXTRA_INTENT);
            if (confirm != null) a.startActivity(confirm);
            return;
        }
        installing = false;
        if (status == PackageInstaller.STATUS_SUCCESS) return;
        if (status == PackageInstaller.STATUS_FAILURE_ABORTED) return;   // the user tapped Cancel
        failed(i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE));
    }

    void failed(String why) {
        installing = false;
        new AlertDialog.Builder(a, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setTitle("Update didn't install")
                .setMessage(why == null ? "Unknown error." : why)
                .setPositiveButton("OK", null)
                .show();
    }

    // ------------------------------------------------------------------ HTTP

    static HttpURLConnection open(String url) throws IOException {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(8_000);
        c.setReadTimeout(30_000);
        c.setUseCaches(false);
        c.setInstanceFollowRedirects(true);   // github.com redirects to the asset host (HTTPS to HTTPS)
        return c;
    }

    static String get(String url) throws IOException {
        HttpURLConnection c = open(url);
        try {
            if (c.getResponseCode() != 200) throw new IOException("HTTP " + c.getResponseCode());
            return NotifyService.read(c.getInputStream());
        } finally {
            c.disconnect();
        }
    }
}

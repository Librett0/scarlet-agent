package dev.scarlet.agent;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.text.InputType;
import android.widget.EditText;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;
import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/**
 * Scarlet on the phone: the page served by the Scarlet server (over Tailscale or the local network), full screen.
 * The server address is asked for on the first start and kept in SharedPreferences; it can be changed from the
 * launcher icon's long-press menu ("Server address") or the "Change address" link of the error page.
 * The page is drawn under transparent system bars; their sizes reach it as the CSS variables
 * --sat (top) and --sab (bottom), and the keyboard shrinks the page instead of covering it.
 * A crash is never silent: it is saved, sent to the computer (POST /app-crash) and shown.
 */
public class MainActivity extends Activity {
    static final String ACTION_SETTINGS = "dev.scarlet.agent.SETTINGS";
    static final String SCHEME = "scarlet-app";   // the error page's link to the address dialog
    String home = "";   // the server address, with a trailing slash; empty until the user enters it
    static final int PICK = 7;

    WebView web;
    FrameLayout frame;
    ValueCallback<Uri[]> picking;
    float top, bottom;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        final Thread.UncaughtExceptionHandler previous = Thread.getDefaultUncaughtExceptionHandler();
        Thread.setDefaultUncaughtExceptionHandler((thread, error) -> {
            report(error);
            if (previous != null) previous.uncaughtException(thread, error);
        });
        home = normalize(prefs().getString("server", ""));
        sendPendingReport();
        try {
            start(state);
        } catch (Throwable error) {   // show the error instead of closing
            report(error);
            TextView text = new TextView(this);
            text.setTextColor(0xffececee);
            text.setBackgroundColor(0xff050505);
            text.setPadding(48, 160, 48, 48);
            text.setTextIsSelectable(true);
            text.setText("Scarlet could not start. The error was sent to the computer.\n\n" + trace(error));
            setContentView(text);
        }
    }

    void start(Bundle state) {
        frame = new FrameLayout(this);
        frame.setBackgroundColor(0xff050505);
        web = new WebView(this);
        web.setBackgroundColor(0xff050505);
        frame.addView(web, new FrameLayout.LayoutParams(-1, -1));
        setContentView(frame);

        getWindow().setDecorFitsSystemWindows(false);
        getWindow().setStatusBarColor(Color.TRANSPARENT);
        getWindow().setNavigationBarColor(Color.TRANSPARENT);
        try {
            WindowInsetsController bars = getWindow().getInsetsController();
            if (bars != null) bars.setSystemBarsAppearance(0, WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS);
        } catch (Throwable ignored) { }

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setUserAgentString(s.getUserAgentString() + " ScarletApp/" + BuildInfo.VERSION);
        s.setTextZoom(100);

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (SCHEME.equals(uri.getScheme())) { askAddress(false); return true; }
                if (!home.isEmpty() && uri.toString().startsWith(home)) return false;
                // links in answers open in the browser, not inside the app
                try { startActivity(new Intent(Intent.ACTION_VIEW, uri)); } catch (Exception ignored) { }
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) { sendInsets(); }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (!request.isForMainFrame() || home.isEmpty()) return;
                view.loadDataWithBaseURL(null, "<html><body style='background:#050505;color:#ececee;font:16px system-ui;"
                        + "display:flex;flex-direction:column;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center;padding:24px'>"
                        + "<div style='font-size:20px;font-weight:600;margin-bottom:8px'>The computer is not reachable</div>"
                        + "<div style='opacity:.6;margin-bottom:20px'>Check the address, that Tailscale is on and that Scarlet runs on the computer.</div>"
                        + "<button onclick=\"location.href='" + home + "'\" style='height:48px;padding:0 24px;border-radius:24px;border:0;"
                        + "background:#a01d45;color:#fff;font:600 16px system-ui'>Try again</button>"
                        + "<a href='" + SCHEME + "://address' style='margin-top:18px;color:#ececee;opacity:.7'>Change address</a></body></html>", "text/html", "utf-8", null);
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (picking != null) picking.onReceiveValue(null);
                picking = callback;
                try { startActivityForResult(params.createIntent(), PICK); }
                catch (Exception e) { picking = null; return false; }
                return true;
            }
        });

        frame.setOnApplyWindowInsetsListener((v, insets) -> {
            float d = getResources().getDisplayMetrics().density;
            android.graphics.Insets sys = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            android.graphics.Insets ime = insets.getInsets(WindowInsets.Type.ime());
            // the keyboard takes the bottom: the page gets shorter, and needs no navigation bar space then
            frame.setPadding(0, 0, 0, ime.bottom);
            top = sys.top / d;
            bottom = ime.bottom > 0 ? 0 : sys.bottom / d;
            sendInsets();
            return WindowInsets.CONSUMED;
        });

        if (home.isEmpty()) askAddress(true);
        else if (state != null) web.restoreState(state);
        else web.loadUrl(home);
        if (ACTION_SETTINGS.equals(getIntent().getAction())) askAddress(false);
    }

    SharedPreferences prefs() { return getSharedPreferences("scarlet", MODE_PRIVATE); }

    /** "host", "host:8087" or a full URL -> a URL with a scheme and a trailing slash; "" when empty. */
    static String normalize(String text) {
        String t = text == null ? "" : text.trim();
        if (t.isEmpty()) return "";
        if (!t.contains("://")) t = "https://" + t;
        return t.endsWith("/") ? t : t + "/";
    }

    void askAddress(boolean first) {
        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine(true);
        input.setHint("https://my-pc.tailnet-name.ts.net");
        input.setText(home);
        AlertDialog.Builder dialog = new AlertDialog.Builder(this)
                .setTitle("Scarlet server address")
                .setMessage("The address of the computer that runs Scarlet, as the phone reaches it (for example the Tailscale name "
                        + "of the PC, with https://, or http://100.x.y.z:8087 without Tailscale Serve).")
                .setView(input)
                .setCancelable(!first || !home.isEmpty())
                .setPositiveButton("Connect", (d, w) -> {
                    String address = normalize(input.getText().toString());
                    if (address.isEmpty()) { if (first) askAddress(true); return; }
                    prefs().edit().putString("server", address).apply();
                    home = address;
                    if (web != null) web.loadUrl(home);
                    sendPendingReport();
                });
        if (!first) dialog.setNegativeButton("Cancel", null);
        dialog.show();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (ACTION_SETTINGS.equals(intent.getAction())) askAddress(false);
    }

    void sendInsets() {
        if (web == null) return;
        web.evaluateJavascript("(function(r){r.style.setProperty('--sat','" + top + "px');r.style.setProperty('--sab','"
                + bottom + "px');r.classList.add('in-app');})(document.documentElement)", null);
    }

    // ---- crash reports -------------------------------------------------------------------------------
    static String trace(Throwable error) {
        StringWriter out = new StringWriter();
        error.printStackTrace(new PrintWriter(out));
        return out.toString();
    }

    File reportFile() { return new File(getFilesDir(), "crash.txt"); }

    void report(Throwable error) {
        String text = "Scarlet " + BuildInfo.VERSION + " on " + Build.MANUFACTURER + " " + Build.MODEL + ", Android "
                + Build.VERSION.RELEASE + " (API " + Build.VERSION.SDK_INT + ")\n" + trace(error);
        try (OutputStream f = new FileOutputStream(reportFile())) { f.write(text.getBytes(StandardCharsets.UTF_8)); }
        catch (Throwable ignored) { }
        Thread send = new Thread(this::sendPendingReportNow);
        send.start();
        try { send.join(4000); } catch (InterruptedException ignored) { }
    }

    void sendPendingReport() { new Thread(this::sendPendingReportNow).start(); }

    void sendPendingReportNow() {
        File file = reportFile();
        if (home.isEmpty() || !file.exists()) return;
        try {
            byte[] body = Files.readAllBytes(file.toPath());
            HttpURLConnection c = (HttpURLConnection) new URL(home + "app-crash").openConnection();
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setConnectTimeout(3000);
            c.setReadTimeout(3000);
            c.setRequestProperty("Content-Type", "text/plain; charset=utf-8");
            c.setRequestProperty("X-Scarlet", "1");
            try (OutputStream o = c.getOutputStream()) { o.write(body); }
            if (c.getResponseCode() == 200) file.delete();
            c.disconnect();
        } catch (Throwable ignored) { }
    }

    // ---- the rest of the activity ---------------------------------------------------------------------
    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        if (request == PICK && picking != null) {
            picking.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(result, data));
            picking = null;
            return;
        }
        super.onActivityResult(request, result, data);
    }

    @Override
    public void onBackPressed() {
        if (web == null) { super.onBackPressed(); return; }
        // the page decides: close a sheet, leave a chat; at the chat list the app goes to the background
        web.evaluateJavascript("window.appBack ? window.appBack() : false", value -> {
            if (!"true".equals(value)) moveTaskToBack(true);
        });
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        if (web != null) web.saveState(out);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web == null) return;
        web.onResume();
        // the system froze the page's connections while it was in the background: let it pick its streams up again
        web.evaluateJavascript("window.appResume && window.appResume()", null);
    }

    @Override
    protected void onPause() { if (web != null) web.onPause(); super.onPause(); }
}

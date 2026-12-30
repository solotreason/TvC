package com.timecard.tracker;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

public class MainActivity extends Activity {

    private static final String APP_HOST = "appassets.local";
    private static final String STORE_FILENAME = "timecard_store_v4.json";
    private static final String ARCHIVE_FILENAME = "timecard_archive_v1.json";
    private static final String EXTRA_WEEK_END_DATE = "EXTRA_WEEK_END_DATE";
    private static final String EXTRA_SHIFT_DATE = "EXTRA_SHIFT_DATE";

    // GitHub Over-The-Air (OTA) Live Update Configuration
    private static final String DEFAULT_GITHUB_REPO = "solotreason/TvC";
    private static final String OTA_DIR_NAME = "ota_bundle";
    private static final String OTA_VERSION_FILENAME = "ota_version.json";
    private static final String PREFS_NAME = "tvc_prefs";
    private static final String PREF_KEY_GITHUB_REPO = "github_repo";
    private static final String PREF_LEGACY_PAYCHECKS_SYNCED = "legacy_paychecks_synced_v1";
    private static final String PREF_DAYFORCE_HISTORY_SYNCED = "dayforce_history_synced_v4";
    private static final String PREF_LAST_DAYFORCE_CHECK_MS = "last_dayforce_check_ms_v4";
    private static final long DAYFORCE_RECHECK_COOLDOWN_MS = 12L * 60L * 60L * 1000L;
    private static final long APP_BASE_BUILD = 2026122903L;
    private static final String APP_BASE_VERSION = "2.26.0";

    private static final int MAX_ZIP_ENTRIES = 256;
    private static final long MAX_ZIP_TOTAL_BYTES = 50L * 1024L * 1024L;
    private static final long DUPLICATE_NOTIF_WINDOW_MS = 15_000L;
    private static final char[] HEX_CHARS = "0123456789abcdef".toCharArray();

    private WebView dashboardWebView;
    private WebView scraperWebView;
    private LinearLayout loginOverlayContainer;
    private TextView loginOverlayTitle;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ExecutorService bgExecutor = Executors.newSingleThreadExecutor();

    private boolean isSyncRunning = false;
    private boolean isInteractiveLoginMode = false;
    private int requestedMaxWeeks = 0; // 0 = all 8+ weeks, 1 = current week only
    private boolean requestedSyncTimeoff = true;
    private final List<String> pendingWeeksQueue = new ArrayList<>();
    private int totalWeeksToSync = 0;
    private int weeksSyncedCount = 0;
    private int weeksFailedCount = 0;
    private int wrapperLoadedPolls = 0;

    private String formatSyncSummaryMessage(String baseMsg) {
        if (weeksFailedCount > 0) {
            return "Synced " + weeksSyncedCount + " week(s) (" + weeksFailedCount + " failed — tap Sync to retry)";
        }
        return baseMsg;
    }
    private int syncGeneration = 0;
    private Runnable syncWatchdogRunnable = null;
    private Runnable pendingWeekReadyCallback = null;
    private Runnable pendingWeekReadyFallback = null;

    // Minimal zero-privilege DOM observer callback for scraperWebView (wakes Java immediately on MutationObserver)
    private class ScraperDomObserver {
        @JavascriptInterface
        public void onWeekReady(final int gen) {
            mainHandler.post(() -> {
                if (!isSyncRunning || gen != syncGeneration) return;
                Runnable cb = pendingWeekReadyCallback;
                if (cb != null) {
                    pendingWeekReadyCallback = null;
                    if (pendingWeekReadyFallback != null) {
                        mainHandler.removeCallbacks(pendingWeekReadyFallback);
                        pendingWeekReadyFallback = null;
                    }
                    cb.run();
                }
            });
        }
    }
    private String pendingNotificationWeekEndDate = null;
    private String pendingNotificationShiftDate = null;
    private volatile boolean isApkDownloading = false;
    private boolean pendingApkInstallAfterPermission = false;
    private String pendingApkUrl = null;
    private String lastPostedNotifSignature = null;
    private long lastPostedNotifAtMs = 0L;
    private String lastDayforceDiag = "";
    private String lastSnapDiag = "";
    private volatile String pendingDayforceSnapshot = "";
    private final AtomicBoolean isOtaCheckRunning = new AtomicBoolean(false);
    private android.window.OnBackInvokedCallback predictiveBackCallback = null;
    private String chainedFullSyncDoneMsg = null;
    private int chainedFullSyncCount = 0;
    private static final String USER_AGENT_DESKTOP =
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";

    private static byte[] readFileFully(File file) throws IOException {
        return PortalHelper.readFileFully(file);
    }

    private String getTimecardPortalUrl() {
        return PortalHelper.getTimecardPortalUrl(this);
    }

    private String getTimeoffPortalUrl() {
        return PortalHelper.getTimeoffPortalUrl(this);
    }

    private String getPaycheckPortalUrl() {
        return PortalHelper.getPaycheckPortalUrl(this);
    }

    private String getLegacyPaycheckPortalUrl() {
        return PortalHelper.getLegacyPaycheckPortalUrl();
    }

    private boolean isLegacyPaychecksSynced() {
        try {
            return getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                    .getBoolean(PREF_LEGACY_PAYCHECKS_SYNCED, false);
        } catch (Exception ignored) {
            return false;
        }
    }

    private void markLegacyPaychecksSynced() {
        try {
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                    .edit()
                    .putBoolean(PREF_LEGACY_PAYCHECKS_SYNCED, true)
                    .apply();
        } catch (Exception ignored) {}
    }

    private boolean isDayforceHistorySynced() {
        try {
            return getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                    .getBoolean(PREF_DAYFORCE_HISTORY_SYNCED, false);
        } catch (Exception ignored) {
            return false;
        }
    }

    private void markDayforceHistorySynced() {
        try {
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                    .edit()
                    .putBoolean(PREF_DAYFORCE_HISTORY_SYNCED, true)
                    .putLong(PREF_LAST_DAYFORCE_CHECK_MS, System.currentTimeMillis())
                    .apply();
        } catch (Exception ignored) {}
    }

    private boolean isWithinDayforceCooldown() {
        try {
            long lastMs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                    .getLong(PREF_LAST_DAYFORCE_CHECK_MS, 0L);
            return lastMs > 0L && (System.currentTimeMillis() - lastMs) < DAYFORCE_RECHECK_COOLDOWN_MS;
        } catch (Exception ignored) {
            return false;
        }
    }

    /**
     * Completes Dayforce sync — or, if this is a full Sync and the one-time 2020-2025 legacy
     * paycheck archive has not been synced yet, seamlessly runs it once before finishing.
     */
    private void finishDayforceOrChainLegacy(String doneMsg, int syncCount, int generation, boolean markDayforceComplete) {
        if (markDayforceComplete) {
            markDayforceHistorySynced();
        }
        CookieManager.getInstance().flush();
        if (weeksSyncedCount > 0 && requestedMaxWeeks == 0 && !isLegacyPaychecksSynced()) {
            chainedFullSyncDoneMsg = doneMsg;
            chainedFullSyncCount = syncCount;
            armSyncWatchdog(generation, 180_000L);
            if (scraperWebView != null) {
                scraperWebView.stopLoading();
                scraperWebView.setAlpha(1f);
            }
            hidePortalOverlayImmediately(scraperWebView);
            sendProgressToDashboard(95, "One-Time Legacy Archive", "Syncing 2020-2025 historical paychecks (one-time)...", false);
            scraperWebView.loadUrl("about:blank");
            mainHandler.postDelayed(() -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                hidePortalOverlayImmediately(scraperWebView);
                scraperWebView.loadUrl(getLegacyPaycheckPortalUrl());
                mainHandler.postDelayed(() -> pollForLegacyPaychecksList(0, generation), 900);
            }, 120);
            return;
        }
        sendFinishToDashboard(true, doneMsg, syncCount, false);
    }

    /**
     * Returns true ONLY when the URL path targets /time-card-viewer or /time-off-viewer (or about:blank).
     * Never matches /welcome.html or external SSO sign-in pages (e.g. microsoftonline.com).
     */
    private boolean isTimecardOrTimeoffViewerUrl(String url) {
        return PortalHelper.isTimecardOrTimeoffViewerUrl(url);
    }

    private boolean isPortalDestinationUrl(String url) {
        return PortalHelper.isPortalDestinationUrl(this, url);
    }

    private void setScraperOverlayInteractive(boolean interactive) {
        if (loginOverlayContainer != null) {
            loginOverlayContainer.setClickable(interactive);
            loginOverlayContainer.setFocusable(interactive);
            loginOverlayContainer.setImportantForAccessibility(
                    interactive ? View.IMPORTANT_FOR_ACCESSIBILITY_YES : View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
            );
        }
        if (scraperWebView != null) {
            scraperWebView.setFocusable(interactive);
            scraperWebView.setFocusableInTouchMode(interactive);
            scraperWebView.setClickable(interactive);
        }
    }

    private void hidePortalOverlayImmediately(WebView view) {
        if (view != null) {
            view.setAlpha(1f);
        }
        setScraperOverlayInteractive(false);
        if (loginOverlayContainer != null) {
            loginOverlayContainer.setVisibility(View.GONE);
        }
        if (dashboardWebView != null) {
            dashboardWebView.bringToFront();
        }
        maskPortalPageVisuals(view);
    }

    /**
     * Keeps scraperWebView 100% covered behind the opaque dashboardWebView while keeping
     * View.VISIBLE so Chromium WebView runs requestAnimationFrame and PDF.js renders canvases.
     */
    private void hideOverlayKeepLayoutBehindDashboard() {
        setScraperOverlayInteractive(false);
        if (loginOverlayContainer != null) {
            loginOverlayContainer.setVisibility(View.VISIBLE);
        }
        if (dashboardWebView != null) {
            dashboardWebView.setBackgroundColor(Color.parseColor("#F8F9FA"));
            dashboardWebView.bringToFront();
        }
    }

    private void maskPortalPageVisuals(WebView view) {
        // Safe no-op: loginOverlayContainer (View.GONE) hides scraperWebView 100% natively
        // without mutating DOM visibility/opacity or breaking AEM/jQuery timecard scripts.
    }

    private void updateOverlayVisibilityForUrl(WebView view, String url) {
        if (view != null) {
            view.setAlpha(1f);
        }
        if (loginOverlayContainer == null) return;
        String lower = url != null ? url.trim().toLowerCase() : "";
        if (!isInteractiveLoginMode && isSyncRunning) {
            hideOverlayKeepLayoutBehindDashboard();
            return;
        }
        if (isTimecardOrTimeoffViewerUrl(lower) || lower.contains("mysignins.microsoft.com")) {
            setScraperOverlayInteractive(false);
            loginOverlayContainer.setVisibility(View.GONE);
        } else if (isInteractiveLoginMode && (lower.startsWith("http://") || lower.startsWith("https://"))) {
            setScraperOverlayInteractive(true);
            loginOverlayContainer.setVisibility(View.VISIBLE);
            loginOverlayContainer.bringToFront();
        } else if (!isInteractiveLoginMode) {
            setScraperOverlayInteractive(false);
            loginOverlayContainer.setVisibility(View.GONE);
        }
    }

    private void armSyncWatchdog(final int generation, long timeoutMs) {
        cancelSyncWatchdog();
        syncWatchdogRunnable = () -> {
            if (isSyncRunning && generation == syncGeneration) {
                sendFinishToDashboard(
                        false,
                        "Sync timed out waiting for portal response. Please tap Sync or Log In to retry.",
                        weeksSyncedCount,
                        !checkCookiesLoggedIn()
                );
            }
        };
        mainHandler.postDelayed(syncWatchdogRunnable, timeoutMs);
    }

    private void cancelSyncWatchdog() {
        if (syncWatchdogRunnable != null) {
            mainHandler.removeCallbacks(syncWatchdogRunnable);
            syncWatchdogRunnable = null;
        }
    }

    private static String quoteForJs(String s) {
        return PortalHelper.quoteForJs(s);
    }

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        WebView.setWebContentsDebuggingEnabled(false);

        Window window = getWindow();
        window.addFlags(WindowManager.LayoutParams.FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS);
        window.setStatusBarColor(Color.parseColor("#1E293B"));

        FrameLayout rootLayout = new FrameLayout(this);
        rootLayout.setLayoutParams(new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
        ));

        // 1. Primary Dashboard WebView
        dashboardWebView = new WebView(this);
        dashboardWebView.setBackgroundColor(Color.parseColor("#F8F9FA"));
        setupWebViewDefaults(dashboardWebView);
        dashboardWebView.setOverScrollMode(View.OVER_SCROLL_NEVER);
        dashboardWebView.getSettings().setCacheMode(WebSettings.LOAD_NO_CACHE);
        dashboardWebView.getSettings().setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        dashboardWebView.addJavascriptInterface(new AndroidNativeBridge(), "AndroidNative");
        dashboardWebView.setWebChromeClient(new WebChromeClient());
        dashboardWebView.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (uri != null && APP_HOST.equalsIgnoreCase(uri.getHost())) {
                    return PortalHelper.loadAppAssetResponse(MainActivity.this, uri.getPath());
                }
                return super.shouldInterceptRequest(view, request);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                dispatchPendingNotificationDeepLink();
                scheduleSilentMissingSnapshotBackfill();
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request != null ? request.getUrl() : null;
                if (uri != null && !APP_HOST.equalsIgnoreCase(uri.getHost())) {
                    String scheme = uri.getScheme() != null ? uri.getScheme().toLowerCase(Locale.ROOT) : "";
                    String urlStr = uri.toString();
                    if ("https".equals(scheme) && urlStr.toLowerCase(Locale.ROOT).contains(".apk") && PortalHelper.isAllowedOtaUrl(urlStr)) {
                        downloadAndInstallApk(urlStr);
                        return true;
                    }
                    if ("https".equals(scheme)) {
                        try {
                            Intent browserIntent = new Intent(Intent.ACTION_VIEW, uri);
                            startActivity(browserIntent);
                        } catch (Exception ignored) {}
                    }
                    // Never allow dashboardWebView (which holds @JavascriptInterface) to navigate off APP_HOST
                    return true;
                }
                return false;
            }
        });

        rootLayout.addView(dashboardWebView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
        ));

        // 2. Background Scraper + Slide-Up Login Sheet Container
        loginOverlayContainer = new LinearLayout(this);
        loginOverlayContainer.setOrientation(LinearLayout.VERTICAL);
        loginOverlayContainer.setBackgroundColor(Color.parseColor("#1E293B"));
        loginOverlayContainer.setVisibility(View.GONE);

        // Top Bar inside Login Sheet
        LinearLayout topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setBackgroundColor(Color.parseColor("#1E293B"));
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        int padH = dpToPx(14);
        int padV = dpToPx(10);
        topBar.setPadding(padH, padV, padH, padV);

        loginOverlayTitle = new TextView(this);
        loginOverlayTitle.setText("Portal Sign-In (Auto-closes after 2FA)");
        loginOverlayTitle.setTextColor(Color.parseColor("#F59E0B"));
        loginOverlayTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        loginOverlayTitle.setTypeface(Typeface.DEFAULT_BOLD);
        LinearLayout.LayoutParams titleParams = new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1.0f
        );
        topBar.addView(loginOverlayTitle, titleParams);

        Button closeBtn = new Button(this);
        closeBtn.setText("Hide / Run in Background");
        closeBtn.setAllCaps(false);
        closeBtn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        closeBtn.setTextColor(Color.parseColor("#1E293B"));
        closeBtn.setBackgroundColor(Color.parseColor("#F59E0B"));
        closeBtn.setPadding(dpToPx(10), dpToPx(4), dpToPx(10), dpToPx(4));
        closeBtn.setOnClickListener(v -> {
            isInteractiveLoginMode = false;
            if (scraperWebView != null) scraperWebView.setAlpha(1f);
            loginOverlayContainer.setVisibility(View.GONE);
        });
        topBar.addView(closeBtn, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        loginOverlayContainer.addView(topBar, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
        ));

        // Scraper WebView
        scraperWebView = new WebView(this);
        scraperWebView.setAlpha(1f);
        setupWebViewDefaults(scraperWebView);
        scraperWebView.addJavascriptInterface(new ScraperDomObserver(), "__tvcObs");

        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        cookieManager.setAcceptThirdPartyCookies(scraperWebView, true);

        scraperWebView.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                // Block heavy images/fonts/trackers when overlay is hidden OR on timecard/timeoff viewer pages,
                // but NEVER block assets on dayforcehcm.com so PDF.js fonts and statement canvases render properly.
                if (request != null && request.getUrl() != null) {
                    String reqUrl = request.getUrl().toString();
                    boolean isDayforceAsset = reqUrl.toLowerCase(Locale.US).contains("dayforcehcm.com");
                    boolean onViewerPage = isTimecardOrTimeoffViewerUrl(reqUrl);
                    if (!isDayforceAsset
                            && (loginOverlayContainer.getVisibility() != View.VISIBLE || onViewerPage)
                            && PortalHelper.isBlockedBackgroundAsset(reqUrl)) {
                        return PortalHelper.emptyAssetResponse();
                    }
                }
                return super.shouldInterceptRequest(view, request);
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request != null ? request.getUrl() : null;
                String targetUrl = uri != null ? uri.toString() : "";
                String scheme = (uri != null && uri.getScheme() != null) ? uri.getScheme().toLowerCase(Locale.US) : "";
                // Block non-HTTPS / dangerous URI schemes (file://, content://, intent://, etc.)
                if (!targetUrl.isEmpty() && !"https".equals(scheme) && !"about".equals(scheme)) {
                    return true;
                }
                if (request == null || request.isForMainFrame()) {
                    updateOverlayVisibilityForUrl(view, targetUrl);
                }
                return false;
            }

            @Override
            public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
                super.onPageStarted(view, url, favicon);
                updateOverlayVisibilityForUrl(view, url);
            }

            @Override
            public void onPageCommitVisible(WebView view, String url) {
                super.onPageCommitVisible(view, url);
                updateOverlayVisibilityForUrl(view, url);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                CookieManager.getInstance().flush();
                updateOverlayVisibilityForUrl(view, url);
                PortalHelper.injectMicrosoftSecurityBypass(MainActivity.this, view);
            }
        });

        loginOverlayContainer.addView(scraperWebView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1.0f
        ));

        rootLayout.addView(loginOverlayContainer, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
        ));

        setContentView(rootLayout);

        // Load main application UI (clean up any older OTA bundle if factory APK was just upgraded)
        cleanupStaleOtaIfFactoryNewer();
        setupNotificationChannel();
        TimecardSyncJobService.schedule(this);
        dashboardWebView.loadUrl("https://" + APP_HOST + "/index.html");
        if (Build.VERSION.SDK_INT >= 33) {
            predictiveBackCallback = () -> {
                if (!handleBackNavigation()) {
                    finish();
                }
            };
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT,
                    predictiveBackCallback
            );
        }
        mainHandler.postDelayed(() -> handleNotificationIntent(getIntent()), 900);
        mainHandler.postDelayed(() -> performOtaCheckAndDownload(false), 3500);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleNotificationIntent(intent);
    }

    private void handleNotificationIntent(Intent intent) {
        if (intent == null || dashboardWebView == null) return;
        final String rawWeekEnd = intent.getStringExtra(EXTRA_WEEK_END_DATE);
        final String rawShiftDate = intent.getStringExtra(EXTRA_SHIFT_DATE);
        final String weekEndDate = (rawWeekEnd != null && rawWeekEnd.matches("^\\d{4}-\\d{2}-\\d{2}$")) ? rawWeekEnd : "";
        final String shiftDate = (rawShiftDate != null && rawShiftDate.matches("^(\\d{4}-\\d{2}-\\d{2}|opt_[A-Za-z0-9_]{1,16})$")) ? rawShiftDate : "";
        if (!weekEndDate.isEmpty() || !shiftDate.isEmpty()) {
            intent.removeExtra(EXTRA_WEEK_END_DATE);
            intent.removeExtra(EXTRA_SHIFT_DATE);
            pendingNotificationWeekEndDate = weekEndDate;
            pendingNotificationShiftDate = shiftDate;
            dispatchPendingNotificationDeepLink();
        }
    }

    private void dispatchPendingNotificationDeepLink() {
        if (dashboardWebView == null) return;
        if ((pendingNotificationWeekEndDate == null || pendingNotificationWeekEndDate.isEmpty())
                && (pendingNotificationShiftDate == null || pendingNotificationShiftDate.isEmpty())) {
            return;
        }
        final String weekArg = JSONObject.quote(pendingNotificationWeekEndDate != null ? pendingNotificationWeekEndDate : "");
        final String shiftArg = JSONObject.quote(pendingNotificationShiftDate != null ? pendingNotificationShiftDate : "");
        final String jsCall = String.format(
                "(function(){if(window.focusShiftFromNotification){window.focusShiftFromNotification(%s,%s);return 'DISPATCHED';}return 'PENDING';})();",
                weekArg,
                shiftArg
        );
        mainHandler.postDelayed(() -> {
            if (dashboardWebView == null) return;
            dashboardWebView.evaluateJavascript(jsCall, result -> {
                if (result != null && result.contains("DISPATCHED")) {
                    pendingNotificationWeekEndDate = null;
                    pendingNotificationShiftDate = null;
                }
            });
        }, 250);
    }

    private void setupNotificationChannel() {
        PortalHelper.setupNotificationChannel(this);
        try {
            if (Build.VERSION.SDK_INT >= 33) {
                if (checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED) {
                    requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 1001);
                }
            }
        } catch (Exception ignored) {}
    }

    private synchronized void postNativeNotification(String title, String body, String weekEndDate, String shiftDate) {
        String sig = (title != null ? title.trim() : "") + "|"
                + (body != null ? body.trim() : "") + "|"
                + (weekEndDate != null ? weekEndDate.trim() : "") + "|"
                + (shiftDate != null ? shiftDate.trim() : "");
        long now = System.currentTimeMillis();
        if (sig.equals(lastPostedNotifSignature) && (now - lastPostedNotifAtMs) < DUPLICATE_NOTIF_WINDOW_MS) {
            return;
        }
        lastPostedNotifSignature = sig;
        lastPostedNotifAtMs = now;
        PortalHelper.postShiftNotification(this, title, body, weekEndDate, shiftDate);
    }

    @SuppressWarnings("deprecation")
    private void setupWebViewDefaults(WebView webView) {
        PortalHelper.setupWebViewDefaults(webView);
        WebSettings settings = webView.getSettings();
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
        settings.setGeolocationEnabled(false);
    }

    private static boolean isValidGitHubRepoSlug(String repo) {
        if (repo == null) return false;
        String trimmed = repo.trim();
        return !trimmed.isEmpty()
                && !trimmed.contains("..")
                && trimmed.matches("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$");
    }

    private String getActiveGitHubRepo() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String stored = prefs.getString(PREF_KEY_GITHUB_REPO, DEFAULT_GITHUB_REPO);
        return isValidGitHubRepoSlug(stored) ? stored.trim() : DEFAULT_GITHUB_REPO;
    }

    private static String computeFileSha256(File file) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        try (InputStream fis = new BufferedInputStream(new FileInputStream(file))) {
            byte[] buf = new byte[8192];
            int n;
            while ((n = fis.read(buf)) > 0) {
                digest.update(buf, 0, n);
            }
        }
        byte[] hashBytes = digest.digest();
        char[] hex = new char[hashBytes.length * 2];
        for (int i = 0; i < hashBytes.length; i++) {
            int v = hashBytes[i] & 0xFF;
            hex[i * 2] = HEX_CHARS[v >>> 4];
            hex[i * 2 + 1] = HEX_CHARS[v & 0x0F];
        }
        return new String(hex);
    }

    private static boolean isValidSha256Hex(String sha256) {
        if (sha256 == null || sha256.length() != 64) return false;
        for (int i = 0; i < 64; i++) {
            char c = sha256.charAt(i);
            boolean ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
            if (!ok) return false;
        }
        return true;
    }

    private static boolean verifyFileSha256(File file, String expectedSha256) {
        if (file == null || !file.exists() || !isValidSha256Hex(expectedSha256)) {
            return false;
        }
        try {
            String actual = computeFileSha256(file);
            String expectedLower = expectedSha256.trim().toLowerCase(Locale.ROOT);
            return MessageDigest.isEqual(
                    actual.getBytes(StandardCharsets.US_ASCII),
                    expectedLower.getBytes(StandardCharsets.US_ASCII)
            );
        } catch (Exception e) {
            return false;
        }
    }

    private static String[] uniqueNonEmptyUrls(String... urls) {
        Set<String> set = new LinkedHashSet<>();
        if (urls != null) {
            for (String u : urls) {
                if (u != null && !u.trim().isEmpty()) {
                    set.add(u.trim());
                }
            }
        }
        return set.toArray(new String[0]);
    }

    private void cleanupStaleOtaIfFactoryNewer() {
        try {
            File f = new File(getFilesDir(), OTA_VERSION_FILENAME);
            if (f.exists()) {
                byte[] b = readFileFully(f);
                if (b.length > 0) {
                    JSONObject otaMeta = new JSONObject(new String(b, StandardCharsets.UTF_8));
                    long otaBuild = otaMeta.optLong("build", 0L);
                    if (APP_BASE_BUILD >= otaBuild) {
                        deleteDirRecursively(new File(getFilesDir(), OTA_DIR_NAME));
                        f.delete();
                    }
                }
            }
        } catch (Exception ignored) {}
    }

    private JSONObject getCurrentOtaInfo() {
        String repo = getActiveGitHubRepo();
        String defaultApkUrl = "https://github.com/" + repo + "/releases/latest/download/Timecard-Tracker.apk";
        try {
            File f = new File(getFilesDir(), OTA_VERSION_FILENAME);
            if (f.exists()) {
                byte[] b = readFileFully(f);
                if (b.length > 0) {
                    JSONObject info = new JSONObject(new String(b, StandardCharsets.UTF_8));
                    info.put("apk_build", APP_BASE_BUILD);
                    info.put("apk_version", APP_BASE_VERSION);
                    long remoteApkBuild = info.optLong("remote_apk_build", 0L);
                    info.put("apk_update_available", remoteApkBuild > APP_BASE_BUILD);
                    String existingApkUrl = info.optString("apk_url", "").trim();
                    if (existingApkUrl.isEmpty() || existingApkUrl.contains("raw.githubusercontent.com/")) {
                        info.put("apk_url", defaultApkUrl);
                    }
                    return info;
                }
            }
        } catch (Exception ignored) {}
        JSONObject def = new JSONObject();
        try {
            def.put("version", APP_BASE_VERSION);
            def.put("build", APP_BASE_BUILD);
            def.put("apk_build", APP_BASE_BUILD);
            def.put("apk_version", APP_BASE_VERSION);
            def.put("apk_update_available", false);
            def.put("apk_url", defaultApkUrl);
            def.put("is_factory", true);
            def.put("github_repo", repo);
        } catch (Exception ignored) {}
        return def;
    }

    private void saveOtaVersionInfo(JSONObject info) {
        try {
            File f = new File(getFilesDir(), OTA_VERSION_FILENAME);
            try (FileOutputStream fos = new FileOutputStream(f, false)) {
                fos.write(info.toString(2).getBytes(StandardCharsets.UTF_8));
            }
        } catch (Exception ignored) {}
    }

    private static void deleteDirRecursively(File dir) {
        if (dir == null || !dir.exists()) return;
        File[] children = dir.listFiles();
        if (children != null) {
            for (File child : children) {
                deleteDirRecursively(child);
            }
        }
        dir.delete();
    }

    private static void unzipBundle(File zipFile, File targetDir) throws IOException {
        if (!targetDir.exists()) targetDir.mkdirs();
        String canonicalTarget = targetDir.getCanonicalPath();

        try (ZipInputStream zis = new ZipInputStream(new BufferedInputStream(new FileInputStream(zipFile)))) {
            ZipEntry entry;
            byte[] buffer = new byte[8192];
            int entryCount = 0;
            long totalExtractedBytes = 0L;
            while ((entry = zis.getNextEntry()) != null) {
                if (++entryCount > MAX_ZIP_ENTRIES) {
                    throw new SecurityException("Zip entry count limit exceeded");
                }
                String entryName = entry.getName();
                if (entryName.startsWith("__MACOSX/") || entryName.endsWith(".DS_Store")) {
                    zis.closeEntry();
                    continue;
                }
                File dest = new File(targetDir, entryName);
                String canonicalDest = dest.getCanonicalPath();
                if (!canonicalDest.startsWith(canonicalTarget + File.separator) && !canonicalDest.equals(canonicalTarget)) {
                    throw new SecurityException("Zip traversal violation: " + entryName);
                }
                if (entry.isDirectory()) {
                    dest.mkdirs();
                } else {
                    File p = dest.getParentFile();
                    if (p != null && !p.exists()) p.mkdirs();
                    try (FileOutputStream fos = new FileOutputStream(dest, false)) {
                        int len;
                        while ((len = zis.read(buffer)) > 0) {
                            totalExtractedBytes += len;
                            if (totalExtractedBytes > MAX_ZIP_TOTAL_BYTES) {
                                throw new SecurityException("Zip uncompressed size limit exceeded");
                            }
                            fos.write(buffer, 0, len);
                        }
                    }
                }
                zis.closeEntry();
            }
        }
    }

    /** Opens an HTTPS connection on an allowed OTA host, validating every redirect hop (up to 5). */
    private HttpURLConnection openValidatedOtaConnection(String startUrl, int connectTimeoutMs, int readTimeoutMs) throws IOException {
        String currentUrl = startUrl;
        for (int hops = 0; hops < 5; hops++) {
            if (!PortalHelper.isAllowedOtaUrl(currentUrl)) {
                return null;
            }
            HttpURLConnection conn = (HttpURLConnection) new URL(currentUrl).openConnection();
            conn.setInstanceFollowRedirects(false);
            conn.setUseCaches(false);
            conn.setConnectTimeout(connectTimeoutMs);
            conn.setReadTimeout(readTimeoutMs);
            conn.setRequestProperty("User-Agent", "TvC-Android/" + APP_BASE_VERSION);
            conn.setRequestProperty("Cache-Control", "no-cache, no-store, must-revalidate");
            conn.setRequestProperty("Pragma", "no-cache");
            int code = conn.getResponseCode();
            if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
                String loc = conn.getHeaderField("Location");
                conn.disconnect();
                if (loc == null || loc.trim().isEmpty()) return null;
                currentUrl = new URL(new URL(currentUrl), loc.trim()).toString();
                continue;
            }
            return conn;
        }
        return null;
    }

    private String fetchJsonWithFailover(String[] urls, int timeoutMs) {
        final int maxJsonBytes = 256 * 1024;
        for (String urlStr : urls) {
            for (int attempt = 0; attempt < 2; attempt++) {
                HttpURLConnection conn = null;
                try {
                    conn = openValidatedOtaConnection(urlStr, timeoutMs, timeoutMs + 1000);
                    if (conn != null) {
                        int code = conn.getResponseCode();
                        if (code == 200) {
                            try (InputStream in = conn.getInputStream();
                                 ByteArrayOutputStream baos = new ByteArrayOutputStream()) {
                                byte[] buf = new byte[8192];
                                int r;
                                int total = 0;
                                while ((r = in.read(buf)) > 0) {
                                    total += r;
                                    if (total > maxJsonBytes) throw new IOException("JSON response exceeded size limit");
                                    baos.write(buf, 0, r);
                                }
                                return baos.toString("UTF-8");
                            }
                        }
                        // Only retry transient 5xx responses; move to next mirror on 4xx
                        if (code < 500) break;
                    }
                } catch (Exception ignored) {
                } finally {
                    if (conn != null) {
                        try { conn.disconnect(); } catch (Exception ignored) {}
                    }
                }
                if (attempt == 0) {
                    try { Thread.sleep(350); } catch (InterruptedException ie) { Thread.currentThread().interrupt(); break; }
                }
            }
        }
        return null;
    }

    private boolean downloadBundleWithFailover(String[] urls, File destinationFile, int timeoutMs, String expectedSha256) {
        final long maxBundleBytes = 100L * 1024L * 1024L;
        if (!isValidSha256Hex(expectedSha256)) {
            return false;
        }
        for (String urlStr : urls) {
            HttpURLConnection conn = null;
            try {
                conn = openValidatedOtaConnection(urlStr, timeoutMs, timeoutMs + 8000);
                if (conn != null && conn.getResponseCode() == 200) {
                    long total = 0L;
                    try (InputStream zin = conn.getInputStream();
                         FileOutputStream zout = new FileOutputStream(destinationFile, false)) {
                        byte[] zbuf = new byte[8192];
                        int zr;
                        while ((zr = zin.read(zbuf)) > 0) {
                            total += zr;
                            if (total > maxBundleBytes) throw new IOException("Download exceeded size limit");
                            zout.write(zbuf, 0, zr);
                        }
                    }
                    if (destinationFile.length() > 500 && verifyFileSha256(destinationFile, expectedSha256)) {
                        return true;
                    }
                    destinationFile.delete();
                }
            } catch (Exception ignored) {
                if (destinationFile.exists()) {
                    destinationFile.delete();
                }
            } finally {
                if (conn != null) {
                    try { conn.disconnect(); } catch (Exception ignored) {}
                }
            }
        }
        return false;
    }

    private void performOtaCheckAndDownload(final boolean manual) {
        if (!isOtaCheckRunning.compareAndSet(false, true)) {
            return;
        }
        bgExecutor.execute(() -> {
            try {
                String repo = getActiveGitHubRepo();
                long nowTs = System.currentTimeMillis();
                String[] candidateVersionUrls = uniqueNonEmptyUrls(
                        "https://github.com/" + repo + "/releases/latest/download/version.json?t=" + nowTs,
                        "https://raw.githubusercontent.com/" + repo + "/main/version.json?t=" + nowTs,
                        "https://cdn.jsdelivr.net/gh/" + repo + "@main/version.json?t=" + nowTs
                );

                String jsonStr = fetchJsonWithFailover(candidateVersionUrls, 3500);
                if (jsonStr == null) {
                    if (manual) {
                        mainHandler.post(() -> {
                            if (dashboardWebView != null) {
                                dashboardWebView.evaluateJavascript(
                                        "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({error:true,message:'Could not reach update server. Check connection.'});}",
                                        null
                                );
                            }
                        });
                    }
                    return;
                }

                JSONObject remote = new JSONObject(jsonStr);
                String remoteVersion = remote.optString("version", APP_BASE_VERSION);
                long remoteBuild = remote.optLong("build", 0L);
                long remoteApkBuild = remote.optLong("apk_build", 0L);
                String releaseNotes = remote.optString("release_notes", "Performance improvements.");
                String defaultBundleUrl = "https://github.com/" + repo + "/releases/latest/download/ota_bundle.zip";
                String defaultApkUrl = "https://github.com/" + repo + "/releases/latest/download/Timecard-Tracker.apk";
                String rawBundleUrl = remote.optString("ota_bundle_url", defaultBundleUrl).trim();
                String bundleUrl = PortalHelper.isAllowedOtaUrl(rawBundleUrl) ? rawBundleUrl : defaultBundleUrl;
                String rawApkUrl = remote.optString("apk_url", defaultApkUrl).trim();
                String apkUrl = PortalHelper.isAllowedOtaUrl(rawApkUrl) ? rawApkUrl : defaultApkUrl;
                String expectedOtaSha256 = remote.optString("ota_sha256", "").trim().toLowerCase(Locale.ROOT);
                String remoteApkSha256 = remote.optString("apk_sha256", "").trim().toLowerCase(Locale.ROOT);
                final boolean apkUpdateAvailable = remoteApkBuild > APP_BASE_BUILD;

                JSONObject current = getCurrentOtaInfo();
                long currentBuild = current.optLong("build", APP_BASE_BUILD);

                // When a newer Native APK is available, skip redundant Web OTA download & reload:
                // the APK already bundles the latest web UI, so present a single 1-tap APK install prompt.
                if (apkUpdateAvailable || remoteBuild <= currentBuild) {
                    if (apkUpdateAvailable || !remoteApkSha256.isEmpty()) {
                        if (apkUpdateAvailable) {
                            current.put("remote_apk_build", remoteApkBuild);
                            current.put("remote_version", remoteVersion);
                            current.put("apk_url", apkUrl);
                        }
                        if (!remoteApkSha256.isEmpty()) {
                            current.put("apk_sha256", remoteApkSha256);
                        }
                        saveOtaVersionInfo(current);
                    }
                    mainHandler.post(() -> {
                        if (dashboardWebView == null) return;
                        if (manual) {
                            // Single update path inside open OTA modal (showOtaCheckResult also reveals APK banner if needed)
                            String js = String.format(
                                    Locale.US,
                                    "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({up_to_date:%b,apk_update_available:%b,version:%s,build:%d,apk_build:%d,local_apk_build:%d,apk_url:%s,notes:%s});}",
                                    !apkUpdateAvailable, apkUpdateAvailable, JSONObject.quote(remoteVersion), remoteBuild, remoteApkBuild, APP_BASE_BUILD, JSONObject.quote(apkUrl), JSONObject.quote(releaseNotes)
                            );
                            dashboardWebView.evaluateJavascript(js, null);
                        } else if (apkUpdateAvailable) {
                            // Notify once per new APK build so user is alerted automatically without manual checking
                            try {
                                SharedPreferences upPrefs = getSharedPreferences(PortalHelper.PREFS_NAME, MODE_PRIVATE);
                                long lastNotifiedBuild = upPrefs.getLong("notified_apk_update_build_v1", 0L);
                                if (remoteApkBuild > lastNotifiedBuild) {
                                    upPrefs.edit().putLong("notified_apk_update_build_v1", remoteApkBuild).apply();
                                    PortalHelper.postShiftNotification(
                                            MainActivity.this,
                                            "TvC Update Available (v" + remoteVersion + ")",
                                            "A new app update is ready. Tap to open TvC and install in 1 tap.",
                                            "",
                                            ""
                                    );
                                }
                            } catch (Exception ignored) {}
                            String apkJs = String.format(
                                    Locale.US,
                                    "if(window.TimecardBridge && window.TimecardBridge.onApkUpdateAvailable){window.TimecardBridge.onApkUpdateAvailable({version:%s,apk_build:%d,local_apk_build:%d,apk_url:%s,notes:%s});}",
                                    JSONObject.quote(remoteVersion), remoteApkBuild, APP_BASE_BUILD, JSONObject.quote(apkUrl), JSONObject.quote(releaseNotes)
                            );
                            dashboardWebView.evaluateJavascript(apkJs, null);
                        }
                    });
                    return;
                }

                if (manual) {
                    mainHandler.post(() -> {
                        if (dashboardWebView != null) {
                            String js = String.format(
                                    Locale.US,
                                    "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({downloading:true,version:%s,build:%d});}",
                                    JSONObject.quote(remoteVersion), remoteBuild
                            );
                            dashboardWebView.evaluateJavascript(js, null);
                        }
                    });
                }

                File zipFile = new File(getFilesDir(), "ota_temp.zip");
                String cacheBustedBundleUrl = bundleUrl + (bundleUrl.contains("?") ? "&t=" : "?t=") + remoteBuild;
                String[] candidateBundleUrls = uniqueNonEmptyUrls(
                        "https://github.com/" + repo + "/releases/latest/download/ota_bundle.zip?t=" + remoteBuild,
                        cacheBustedBundleUrl,
                        "https://raw.githubusercontent.com/" + repo + "/main/static/ota_bundle.zip?t=" + remoteBuild,
                        "https://cdn.jsdelivr.net/gh/" + repo + "@main/static/ota_bundle.zip?t=" + remoteBuild
                );

                boolean downloaded = downloadBundleWithFailover(candidateBundleUrls, zipFile, 8000, expectedOtaSha256);
                if (!downloaded || !zipFile.exists()) {
                    if (zipFile.exists()) zipFile.delete();
                    if (manual) {
                        mainHandler.post(() -> {
                            if (dashboardWebView != null) {
                                dashboardWebView.evaluateJavascript(
                                        "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({error:true,message:'Failed downloading verified update package.'});}",
                                        null
                                );
                            }
                        });
                    }
                    return;
                }

                // Mandatory SHA-256 cryptographic verification on ota_temp.zip before extraction
                if (!verifyFileSha256(zipFile, expectedOtaSha256)) {
                    zipFile.delete();
                    if (manual) {
                        mainHandler.post(() -> {
                            if (dashboardWebView != null) {
                                dashboardWebView.evaluateJavascript(
                                        "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({error:true,message:'OTA SHA-256 verification failed. Tampered or corrupted package deleted.'});}",
                                        null
                                );
                            }
                        });
                    }
                    return;
                }

                File stagingDir = new File(getFilesDir(), "ota_staging");
                deleteDirRecursively(stagingDir);
                try {
                    unzipBundle(zipFile, stagingDir);
                } finally {
                    if (zipFile.exists()) {
                        zipFile.delete();
                    }
                }

                // Validate extracted bundle
                File validRoot = stagingDir;
                if (!new File(validRoot, "index.html").exists() && new File(stagingDir, "static").isDirectory()) {
                    validRoot = new File(stagingDir, "static");
                }

                if (!new File(validRoot, "index.html").exists() && !new File(validRoot, "app.js").exists()) {
                    deleteDirRecursively(stagingDir);
                    if (manual) {
                        mainHandler.post(() -> {
                            if (dashboardWebView != null) {
                                dashboardWebView.evaluateJavascript(
                                        "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({error:true,message:'Invalid update package format.'});}",
                                        null
                                );
                            }
                        });
                    }
                    return;
                }

                File otaDir = new File(getFilesDir(), OTA_DIR_NAME);
                File otaOld = new File(getFilesDir(), "ota_bundle_old");
                deleteDirRecursively(otaOld);

                if (otaDir.exists()) {
                    otaDir.renameTo(otaOld);
                }

                boolean renamed = validRoot.renameTo(otaDir);
                if (!renamed) {
                    otaDir.mkdirs();
                    File[] list = validRoot.listFiles();
                    if (list != null) {
                        for (File sf : list) {
                            sf.renameTo(new File(otaDir, sf.getName()));
                        }
                    }
                }
                if (!new File(otaDir, "index.html").exists() && otaOld.exists()) {
                    deleteDirRecursively(otaDir);
                    otaOld.renameTo(otaDir);
                }
                deleteDirRecursively(stagingDir);
                deleteDirRecursively(otaOld);

                JSONObject newMeta = new JSONObject();
                newMeta.put("version", remoteVersion);
                newMeta.put("build", remoteBuild);
                newMeta.put("remote_apk_build", remoteApkBuild);
                newMeta.put("apk_url", apkUrl);
                if (!expectedOtaSha256.isEmpty()) {
                    newMeta.put("ota_sha256", expectedOtaSha256);
                }
                if (!remoteApkSha256.isEmpty()) {
                    newMeta.put("apk_sha256", remoteApkSha256);
                }
                newMeta.put("release_notes", releaseNotes);
                newMeta.put("github_repo", repo);
                newMeta.put("installed_at", System.currentTimeMillis());
                saveOtaVersionInfo(newMeta);

                mainHandler.post(() -> {
                    if (manual && !isSyncRunning && !apkUpdateAvailable && dashboardWebView != null) {
                        Toast.makeText(this, "Updated to v" + remoteVersion + " (Build " + remoteBuild + ")!", Toast.LENGTH_SHORT).show();
                        dashboardWebView.clearCache(true);
                        dashboardWebView.reload();
                    } else if (dashboardWebView != null) {
                        // Never forcibly reload the live dashboard on background startup checks (prevents table disappear/reappear flicker).
                        // Instead, stage the OTA bundle for next launch and surface a clean non-disruptive update banner.
                        String js;
                        if (apkUpdateAvailable) {
                            js = String.format(
                                    Locale.US,
                                    "if(window.TimecardBridge && window.TimecardBridge.onApkUpdateAvailable){window.TimecardBridge.onApkUpdateAvailable({version:%s,apk_build:%d,local_apk_build:%d,apk_url:%s,notes:%s});}",
                                    JSONObject.quote(remoteVersion), remoteApkBuild, APP_BASE_BUILD, JSONObject.quote(apkUrl), JSONObject.quote(releaseNotes)
                            );
                        } else {
                            js = String.format(
                                    Locale.US,
                                    "if(window.TimecardBridge && window.TimecardBridge.onOtaUpdateReady){window.TimecardBridge.onOtaUpdateReady({version:%s,build:%d,apk_update_available:false,apk_build:%d,local_apk_build:%d,apk_url:%s,notes:%s});}",
                                    JSONObject.quote(remoteVersion), remoteBuild, remoteApkBuild, APP_BASE_BUILD, JSONObject.quote(apkUrl), JSONObject.quote(releaseNotes)
                            );
                        }
                        if (manual) {
                            js += String.format(
                                    Locale.US,
                                    "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({update_installed:true,apk_update_available:%b,version:%s,build:%d,apk_build:%d,local_apk_build:%d,apk_url:%s,notes:%s});}",
                                    apkUpdateAvailable, JSONObject.quote(remoteVersion), remoteBuild, remoteApkBuild, APP_BASE_BUILD, JSONObject.quote(apkUrl), JSONObject.quote(releaseNotes)
                            );
                        }
                        dashboardWebView.evaluateJavascript(js, null);
                    }
                });

            } catch (Exception e) {
                if (manual) {
                    mainHandler.post(() -> {
                        if (dashboardWebView != null) {
                            String js = String.format(
                                    "if(window.TimecardBridge && window.TimecardBridge.onOtaCheckResult){window.TimecardBridge.onOtaCheckResult({error:true,message:%s});}",
                                    JSONObject.quote("Update check failed: " + (e.getMessage() != null ? e.getMessage() : "Network error"))
                            );
                            dashboardWebView.evaluateJavascript(js, null);
                        }
                    });
                }
            } finally {
                isOtaCheckRunning.set(false);
            }
        });
    }

    private int dpToPx(int dp) {
        return Math.round(TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, dp, getResources().getDisplayMetrics()
        ));
    }

    private void setAuthenticatedFlag(boolean auth) {
        try {
            PortalHelper.setAuthenticatedFlag(this, auth);
            if (auth) {
                TimecardSyncJobService.schedule(this);
            } else {
                TimecardSyncJobService.cancel(this);
            }
        } catch (Exception ignored) {}
    }

    private boolean checkCookiesLoggedIn() {
        return PortalHelper.checkCookiesLoggedIn(this);
    }

    private void sendProgressToDashboard(int pct, String stage, String msg, boolean reqLogin) {
        mainHandler.post(() -> {
            String js = String.format(
                    "if(window.TimecardBridge){window.TimecardBridge.updateProgress(%d,%s,%s,%b);}",
                    pct, JSONObject.quote(stage), JSONObject.quote(msg), reqLogin
            );
            dashboardWebView.evaluateJavascript(js, null);
        });
    }

    private void sendFinishToDashboard(boolean success, String msg, int weeksSynced, boolean reqLogin) {
        syncGeneration++;
        isSyncRunning = false;
        chainedFullSyncDoneMsg = null;
        chainedFullSyncCount = 0;
        isInteractiveLoginMode = false;
        wrapperLoadedPolls = 0;
        cancelSyncWatchdog();
        mainHandler.post(() -> {
            hidePortalOverlayImmediately(scraperWebView);
            String js = String.format(
                    "if(window.TimecardBridge){window.TimecardBridge.finishSync(%b,%s,%d,%b);}",
                    success, quoteForJs(msg), weeksSynced, reqLogin
            );
            dashboardWebView.evaluateJavascript(js, null);

            // Reclaim resources: clear scraperWebView when idle (avoid onPause() which can stall WebView timers on some devices)
            try {
                if (scraperWebView != null && (loginOverlayContainer == null || loginOverlayContainer.getVisibility() != View.VISIBLE)) {
                    scraperWebView.stopLoading();
                    PortalHelper.setupWebViewDefaults(scraperWebView);
                    scraperWebView.loadUrl("about:blank");
                }
            } catch (Exception ignored) {}

            // Bidirectional Cloud Vault sync (Android <-> Desktop) integrated into main Sync
            if (success) {
                try {
                    getSharedPreferences(PortalHelper.PREFS_NAME, MODE_PRIVATE)
                            .edit()
                            .remove(PortalHelper.PREF_AUTH_SESSION_EXPIRED)
                            .remove(PortalHelper.PREF_SESSION_EXPIRED_NOTIFIED)
                            .apply();
                } catch (Exception ignored) {}
                bgExecutor.execute(() -> {
                    try {
                        JSONObject cfg = new JSONObject(PortalHelper.getCloudSyncConfigPublicJson(MainActivity.this));
                        if (cfg.optBoolean("configured", false)) {
                            String resJson = PortalHelper.syncWithCloudVault(MainActivity.this);
                            mainHandler.post(() -> {
                                if (dashboardWebView != null) {
                                    dashboardWebView.evaluateJavascript(
                                            "if(window.onCloudSyncResult){window.onCloudSyncResult(" + resJson + ");}",
                                            null
                                    );
                                }
                            });
                        }
                    } catch (Exception ignored) {}
                });
            }
        });
    }

    // Monitor scraperWebView until .timecard-wrapper genuinely loads or login/SSO is detected
    private void pollForTimecardWrapper(final int attempt, final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;

        if (!isInteractiveLoginMode && attempt > 40) {
            sendFinishToDashboard(
                    false,
                    "Timed out connecting to Time Card Viewer. Please tap Sync to retry or Log In if your session expired.",
                    weeksSyncedCount,
                    true
            );
            return;
        }

        if (attempt > 220) {
            sendFinishToDashboard(false, "Timed out waiting for Time Card Viewer.", weeksSyncedCount, true);
            return;
        }

        String checkJs = "(function(){" +
                "function isDomShown(el) {" +
                "  if (!el) return false;" +
                "  var cur = el;" +
                "  while (cur && cur.nodeType === 1) {" +
                "    var st = window.getComputedStyle(cur);" +
                "    if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;" +
                "    cur = cur.parentElement;" +
                "  }" +
                "  return true;" +
                "}" +
                "var href = (window.location.href || '').toLowerCase();" +
                "var pathOnly = href.split('?')[0].split('#')[0];" +
                "var isViewerPath = pathOnly.indexOf('/time-card-viewer') !== -1 || pathOnly.indexOf('/time-off-viewer') !== -1;" +
                "var w = document.querySelector('.timecard-wrapper');" +
                "var hasDropdown = !!document.querySelector('.timecard-date-dropdown');" +
                "var hasRealTimecardDom = !!(w && (hasDropdown || document.querySelector('#tcvLoader') || document.querySelector('.list-view') || document.querySelector('tr.timecard-card')));" +
                "if (hasRealTimecardDom) {" +
                "  var lv = document.querySelector('.list-view');" +
                "  if (lv && !lv.classList.contains('active')) {" +
                "    try { lv.click(); } catch(e) {}" +
                "  }" +
                "  var loader = document.querySelector('#tcvLoader');" +
                "  var loaderVisible = !!(loader && window.getComputedStyle(loader).display !== 'none' && isDomShown(loader));" +
                "  var rows = document.querySelectorAll('tr.timecard-card');" +
                "  var opts = document.querySelectorAll('.timecard-date-dropdown select option');" +
                "  if (!loaderVisible && (rows.length > 0 || opts.length > 0)) return 'READY';" +
                "  if (hasDropdown && " + wrapperLoadedPolls + " >= 6) return 'READY';" +
                "  return 'PORTAL_LOADING';" +
                "}" +
                "var body = document.body ? (document.body.innerText || '').toLowerCase() : '';" +
                "var kmsiBtn = document.querySelector('#idSIButton9');" +
                "var isKmsi = document.querySelector('#KmsiDescription') || document.querySelector('#idBtn_Back') || body.indexOf('stay signed in?') !== -1;" +
                "if (kmsiBtn && isKmsi && isDomShown(kmsiBtn)) {" +
                "  kmsiBtn.click(); return 'BYPASSING_KMSI';" +
                "}" +
                "var skipCandidates = Array.from(document.querySelectorAll('a, button, input[type=\"button\"], input[type=\"submit\"]'));" +
                "for (var i = 0; i < skipCandidates.length; i++) {" +
                "  if (!isDomShown(skipCandidates[i])) continue;" +
                "  var txt = (skipCandidates[i].innerText || skipCandidates[i].value || '').trim().toLowerCase();" +
                "  var id = (skipCandidates[i].id || '').toLowerCase();" +
                "  if (txt.indexOf('skip for now') !== -1 || txt.indexOf('ask later') !== -1 || txt.indexOf('skip setup') !== -1 || txt.indexOf('no thanks') !== -1 || id === 'btnasklater' || id === 'skiplink' || id.indexOf('asklater') !== -1) {" +
                "    skipCandidates[i].click(); return 'BYPASSING_SECURITY';" +
                "  }" +
                "}" +
                "var isSecurityScreen = href.indexOf('mysignins.microsoft.com') !== -1 ||" +
                "                       body.indexOf('more information required') !== -1 ||" +
                "                       body.indexOf('keep your account secure') !== -1 ||" +
                "                       body.indexOf('help us protect your account') !== -1 ||" +
                "                       body.indexOf('secure your account') !== -1;" +
                "if (isSecurityScreen) return 'FORCE_REDIRECT_PORTAL';" +
                "if (pathOnly.indexOf('/welcome.html') !== -1 || pathOnly.indexOf('/welcome') !== -1 || pathOnly.indexOf('/login') !== -1 || pathOnly.indexOf('/signin') !== -1 || href.indexOf('login.microsoftonline.com') !== -1) {" +
                "  return 'LOGIN';" +
                "}" +
                "var loginInputSelectors = 'input[name=\"loginfmt\"], #i0116, #i0118, input[name=\"passwd\"], input[type=\"password\"], input[type=\"email\"], input[name*=\"user\" i], #userID, input[id*=\"user\" i], input[name=\"pf.username\"], input[name=\"pf.pass\"], #idRichContext_DisplaySign, #idTxtBx_SAOTCC_OTC, input[name=\"otc\"], #idDiv_SAOTCAS_Description, #idSignInAnotherWay, .table[role=\"listbox\"]';" +
                "var inputs = document.querySelectorAll(loginInputSelectors);" +
                "for (var j = 0; j < inputs.length; j++) {" +
                "  var inp = inputs[j];" +
                "  if (inp && (inp.tagName !== 'INPUT' || (inp.type || '').toLowerCase() !== 'hidden') && isDomShown(inp)) {" +
                "    return 'LOGIN';" +
                "  }" +
                "}" +
                "if (!isViewerPath || document.readyState === 'complete') {" +
                "  var loginLinks = document.querySelectorAll('a[href*=\"login\" i], button[class*=\"login\" i]');" +
                "  for (var k = 0; k < loginLinks.length; k++) {" +
                "    if (isDomShown(loginLinks[k])) return 'LOGIN';" +
                "  }" +
                "}" +
                "return 'WAITING';" +
                "})();";

        final AtomicBoolean pollAnswered = new AtomicBoolean(false);
        final Runnable pollFallback = () -> {
            if (!pollAnswered.compareAndSet(false, true)) return;
            if (!isSyncRunning || generation != syncGeneration) return;
            String curUrl = scraperWebView != null ? scraperWebView.getUrl() : "";
            String hostHint = "";
            try {
                Uri u = Uri.parse(curUrl != null ? curUrl : "");
                if (u.getHost() != null && !u.getHost().isEmpty()) {
                    hostHint = " (" + u.getHost() + ")";
                }
            } catch (Exception ignored) {}
            int waitPct = Math.min(19, 15 + ((attempt + 1) / 4));
            sendProgressToDashboard(waitPct, "Connecting", "Waiting for portal redirect" + hostHint + "...", false);
            pollForTimecardWrapper(attempt + 1, generation);
        };
        mainHandler.postDelayed(pollFallback, 3500);

        scraperWebView.evaluateJavascript(checkJs, value -> {
            if (!pollAnswered.compareAndSet(false, true)) return;
            mainHandler.removeCallbacks(pollFallback);
            if (!isSyncRunning || generation != syncGeneration) return;
            String status = value != null ? value.replace("\"", "") : "WAITING";
            if ("READY".equals(status)) {
                wrapperLoadedPolls = 0;
                isInteractiveLoginMode = false;
                setAuthenticatedFlag(true);
                CookieManager.getInstance().flush();
                hidePortalOverlayImmediately(scraperWebView);
                sendProgressToDashboard(25, "Processing", "Time Card Viewer loaded. Expanding shift cards...", false);
                extractInitialWeekAndQueueDropdown(generation);
            } else if ("PORTAL_LOADING".equals(status)) {
                // .timecard-wrapper is already mounted; use MutationObserver to wake immediately once #tcvLoader hides & cards mount
                if (wrapperLoadedPolls == 0) {
                    isInteractiveLoginMode = false;
                    setAuthenticatedFlag(true);
                    CookieManager.getInstance().flush();
                    hidePortalOverlayImmediately(scraperWebView);
                    sendProgressToDashboard(20, "Authenticated", "Signed in! Loading your timecards in background...", false);
                }
                wrapperLoadedPolls++;
                if (pendingWeekReadyFallback != null) {
                    mainHandler.removeCallbacks(pendingWeekReadyFallback);
                }
                pendingWeekReadyCallback = () -> {
                    if (!isSyncRunning || generation != syncGeneration) return;
                    wrapperLoadedPolls = 0;
                    sendProgressToDashboard(25, "Processing", "Time Card Viewer loaded. Expanding shift cards...", false);
                    extractInitialWeekAndQueueDropdown(generation);
                };
                pendingWeekReadyFallback = () -> {
                    if (!isSyncRunning || generation != syncGeneration) return;
                    pendingWeekReadyCallback = null;
                    pendingWeekReadyFallback = null;
                    pollForTimecardWrapper(attempt + 1, generation);
                };
                mainHandler.postDelayed(pendingWeekReadyFallback, 2500);
                String initObsJs = "(function(gen){" +
                        "try { if (window.__tvcWeekObs) { window.__tvcWeekObs.disconnect(); window.__tvcWeekObs = null; } } catch(e) {}" +
                        "var fired = false;" +
                        "var checkReady = function(){" +
                        "  if (fired) return true;" +
                        "  var loader = document.querySelector('#tcvLoader');" +
                        "  var loaderVis = !!(loader && window.getComputedStyle(loader).display !== 'none');" +
                        "  var rows = document.querySelectorAll('tr.timecard-card');" +
                        "  var opts = document.querySelectorAll('.timecard-date-dropdown select option');" +
                        "  if (!loaderVis && (rows.length > 0 || opts.length > 0)) {" +
                        "    fired = true;" +
                        "    try { if (window.__tvcWeekObs) { window.__tvcWeekObs.disconnect(); window.__tvcWeekObs = null; } } catch(e) {}" +
                        "    if (window.__tvcObs && window.__tvcObs.onWeekReady) window.__tvcObs.onWeekReady(gen);" +
                        "    return true;" +
                        "  }" +
                        "  return false;" +
                        "};" +
                        "if (!checkReady()) {" +
                        "  var target = document.querySelector('.timecard-wrapper') || document.body;" +
                        "  if (target) {" +
                        "    window.__tvcWeekObs = new MutationObserver(function(){ checkReady(); });" +
                        "    window.__tvcWeekObs.observe(target, { childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class'] });" +
                        "  }" +
                        "}" +
                        "return 'OBSERVING';" +
                        "})(" + generation + ");";
                scraperWebView.evaluateJavascript(initObsJs, null);
            } else if ("FORCE_REDIRECT_PORTAL".equals(status)) {
                hidePortalOverlayImmediately(scraperWebView);
                scraperWebView.loadUrl(getTimecardPortalUrl());
                mainHandler.postDelayed(() -> pollForTimecardWrapper(attempt + 1, generation), 1000);
            } else if ("BYPASSING_SECURITY".equals(status) || "BYPASSING_KMSI".equals(status)) {
                hidePortalOverlayImmediately(scraperWebView);
                mainHandler.postDelayed(() -> pollForTimecardWrapper(attempt + 1, generation), 500);
            } else if ("LOGIN".equals(status)) {
                wrapperLoadedPolls = 0;
                if (isInteractiveLoginMode) {
                    if (scraperWebView != null) scraperWebView.setAlpha(1f);
                    setScraperOverlayInteractive(true);
                    loginOverlayContainer.setVisibility(View.VISIBLE);
                    loginOverlayContainer.bringToFront();
                    sendProgressToDashboard(15, "Login Required", "Please sign in and complete 2FA in the window...", false);
                    mainHandler.postDelayed(() -> pollForTimecardWrapper(attempt + 1, generation), 800);
                } else {
                    // Non-interactive background/Sync button: allow ~4s (6 polls) for silent cookie SSO redirects, then fail fast
                    hidePortalOverlayImmediately(scraperWebView);
                    if (attempt < 6) {
                        mainHandler.postDelayed(() -> pollForTimecardWrapper(attempt + 1, generation), 650);
                    } else {
                        setAuthenticatedFlag(false);
                        sendFinishToDashboard(false, "Session expired. Please tap Log In to sign in.", weeksSyncedCount, true);
                    }
                }
            } else {
                String currentUrl = scraperWebView != null ? scraperWebView.getUrl() : "";
                updateOverlayVisibilityForUrl(scraperWebView, currentUrl);
                if (attempt >= 4 && attempt % 4 == 0) {
                    String hostHint = "";
                    try {
                        Uri u = Uri.parse(currentUrl != null ? currentUrl : "");
                        if (u.getHost() != null && !u.getHost().isEmpty()) {
                            hostHint = " (" + u.getHost() + ")";
                        }
                    } catch (Exception ignored) {}
                    int waitPct = Math.min(19, 15 + (attempt / 8));
                    sendProgressToDashboard(waitPct, "Connecting", "Waiting for portal page" + hostHint + "...", false);
                }
                mainHandler.postDelayed(() -> pollForTimecardWrapper(attempt + 1, generation), 500);
            }
        });
    }

    // Batch-expand all shift accordions and extract initial week + dropdown options
    private void extractInitialWeekAndQueueDropdown(final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        String batchExpandJs = "(function(){" +
                "try {" +
                "  var lv = document.querySelector('.list-view');" +
                "  if (lv && !lv.classList.contains('active')) lv.click();" +
                "  document.querySelectorAll('tr.timecard-card').forEach(function(r){" +
                "    if(!r.classList.contains('activeRow')) r.click();" +
                "  });" +
                "} catch(e) {}" +
                "return 'EXPANDED';" +
                "})();";

        scraperWebView.evaluateJavascript(batchExpandJs, v -> {
            mainHandler.postDelayed(() -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                scraperWebView.evaluateJavascript("(function(){var el = document.querySelector('.timecard-wrapper'); return el ? el.outerHTML : (document.documentElement ? document.documentElement.outerHTML : '');})()", htmlJson -> {
                    if (!isSyncRunning || generation != syncGeneration) return;
                    String rawHtml = unquoteJsString(htmlJson);
                    if (rawHtml == null || rawHtml.trim().isEmpty() || !rawHtml.contains("timecard-wrapper")) {
                        sendFinishToDashboard(false, "Could not read Time Card Viewer page. Please tap Sync to retry.", weeksSyncedCount, false);
                        return;
                    }
                    String bridgeJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.ingestWeekHtml) ? window.TimecardBridge.ingestWeekHtml(" + quoteForJs(rawHtml) + ", null) : '[]';}catch(e){return '[]';}})()";
                    dashboardWebView.evaluateJavascript(bridgeJs, availWeeksJson -> {
                        if (!isSyncRunning || generation != syncGeneration) return;
                        weeksSyncedCount = 1;
                        pendingWeeksQueue.clear();

                        // Collect & ingest corrections ONLY if this week has an unresolved punch audit (0ms skip otherwise)
                        collectWeekCorrectionsIfNeeded(generation, "", () -> {
                            if (!isSyncRunning || generation != syncGeneration) return;

                            // If refreshing ONLY the current week, skip finalized weeks
                            if (requestedMaxWeeks == 1) {
                                if (requestedSyncTimeoff) {
                                    syncTimeOffBank(generation);
                                } else {
                                    CookieManager.getInstance().flush();
                                    sendFinishToDashboard(
                                            true,
                                            "Current week refreshed!",
                                            1,
                                            false
                                    );
                                }
                                return;
                            }

                            // Smart incremental sync: skip older Finalized weeks already stored locally with shifts
                            String skipFinalJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.getSyncedFinalWeekDatesJson) ? window.TimecardBridge.getSyncedFinalWeekDatesJson() : '[]';}catch(e){return '[]';}})()";
                            dashboardWebView.evaluateJavascript(skipFinalJs, skipFinalJson -> {
                                if (!isSyncRunning || generation != syncGeneration) return;
                                Set<String> alreadyFinalSet = new LinkedHashSet<>();
                                try {
                                    JSONArray skipArr = new JSONArray(unquoteJsString(skipFinalJson));
                                    for (int s = 0; s < skipArr.length(); s++) {
                                        String d = skipArr.optString(s, "").trim();
                                        if (!d.isEmpty()) alreadyFinalSet.add(d);
                                    }
                                } catch (Exception ignored) {}

                                try {
                                    String cleanJson = unquoteJsString(availWeeksJson);
                                    JSONArray arr = new JSONArray(cleanJson);
                                    int limit = requestedMaxWeeks > 0 ? Math.min(arr.length(), requestedMaxWeeks) : arr.length();
                                    for (int i = 1; i < limit; i++) {
                                        String wk = arr.optString(i, "").trim();
                                        if (!wk.isEmpty() && !alreadyFinalSet.contains(wk)) {
                                            pendingWeeksQueue.add(wk);
                                        }
                                    }
                                } catch (Exception ignored) {}

                                totalWeeksToSync = pendingWeeksQueue.size() + 1;
                                processNextWeekInQueue(1, generation);
                            });
                        });
                    });
                });
            }, 80);
        });
    }

    private void collectWeekCorrectionsIfNeeded(final int generation, final String weekEndDate, final Runnable onComplete) {
        if (!isSyncRunning || generation != syncGeneration || dashboardWebView == null) return;
        String checkNeedJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.getDatesNeedingCorrectionsJson) ? window.TimecardBridge.getDatesNeedingCorrectionsJson("
                + quoteForJs(weekEndDate != null ? weekEndDate : "") + ") : '[]';}catch(e){return '[]';}})()";
        dashboardWebView.evaluateJavascript(checkNeedJs, datesJsonVal -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String datesJson = unquoteJsString(datesJsonVal);
            if (datesJson == null || !datesJson.startsWith("[") || datesJson.length() <= 2) {
                if (onComplete != null) onComplete.run();
                return;
            }
            collectWeekCorrectionsThen(generation, datesJson, onComplete);
        });
    }

    private void collectWeekCorrectionsThen(final int generation, final String targetDatesJson, final Runnable onComplete) {
        if (!isSyncRunning || generation != syncGeneration || scraperWebView == null) return;
        String collectCorrJs = "(function(targetDatesJson){" +
                "window.__tvcCorrDone = false; window.__tvcCorrResult = '[]';" +
                "(async function(){" +
                "  try {" +
                "    var targetSet = null;" +
                "    try { var parsedTargets = JSON.parse(targetDatesJson || '[]'); if (Array.isArray(parsedTargets) && parsedTargets.length > 0) { targetSet = {}; parsedTargets.forEach(function(x){ targetSet[x] = true; }); } } catch(e) {}" +
                "    var sleep = function(ms){ return new Promise(function(r){ setTimeout(r, ms); }); };" +
                "    var deadline = Date.now() + 5500;" +
                "    var out = []; var seen = {};" +
                "    var dates = [];" +
                "    document.querySelectorAll('.timecard-list-view tr.timecard-card[data-date]').forEach(function(tr){" +
                "      var d = (tr.getAttribute('data-date') || '').trim();" +
                "      var txt = (tr.textContent || '').toLowerCase();" +
                "      if (!d || txt.indexOf('no card') !== -1) return;" +
                "      if (targetSet && !targetSet[d]) return;" +
                "      if (document.querySelector('.view-corrections-btn[data-view-date=\"' + d + '\"]')) dates.push(d);" +
                "    });" +
                "    for (var i = 0; i < dates.length && Date.now() < deadline; i++) {" +
                "      var btn = document.querySelector('.timecard-list-view .view-corrections-btn[data-view-date=\"' + dates[i] + '\"]') || document.querySelector('.view-corrections-btn[data-view-date=\"' + dates[i] + '\"]');" +
                "      if (!btn) continue;" +
                "      try { btn.click(); } catch(e) {}" +
                "      for (var w = 0; w < 10 && Date.now() < deadline; w++) {" +
                "        await sleep(100);" +
                "        var rowsNow = document.querySelectorAll('.viewcorrections-data__data tr');" +
                "        var errNow = document.querySelector('.viewcorrections-wrapper__errorMessage');" +
                "        if (rowsNow.length > 0 || (errNow && getComputedStyle(errNow).display !== 'none')) break;" +
                "      }" +
                "      var editorByTs = {};" +
                "      var trs = Array.from(document.querySelectorAll('.viewcorrections-data__data tr'));" +
                "      for (var r = 0; r < trs.length; r++) {" +
                "        var tds = trs[r].querySelectorAll('td');" +
                "        if (tds.length < 8) continue;" +
                "        var ts = (tds[0].textContent || '').trim();" +
                "        var edCell = tds[6];" +
                "        var edEl = edCell.querySelector('.editor-name');" +
                "        if (!edEl && !editorByTs[ts] && Date.now() < deadline) {" +
                "          var kb = edCell.querySelector('.toggle-editor-btn');" +
                "          if (kb) { try { kb.click(); } catch(e) {} for (var k = 0; k < 10 && Date.now() < deadline; k++) { await sleep(100); edEl = edCell.querySelector('.editor-name'); if (edEl && edEl.textContent && edEl.textContent.trim()) break; } }" +
                "        }" +
                "        var ed = (edEl ? edEl.textContent : edCell.textContent || '').trim();" +
                "        if (ed.toLowerCase() === 'more_vert' || ed.toLowerCase() === 'more vert') ed = '';" +
                "        if (ed) editorByTs[ts] = ed; else if (editorByTs[ts]) ed = editorByTs[ts];" +
                "        var rec = { timestamp: ts, card_type: (tds[1].textContent||'').trim(), action: (tds[2].textContent||'').trim(), item: (tds[3].textContent||'').trim(), old_val: (tds[4].textContent||'').trim(), new_val: (tds[5].textContent||'').trim(), edited_by: ed, reason_code: (tds[7].textContent||'').trim() };" +
                "        var sig = rec.timestamp + '|' + rec.item + '|' + rec.old_val + '|' + rec.new_val;" +
                "        if (!seen[sig]) { seen[sig] = true; out.push(rec); }" +
                "      }" +
                "      var closeBtn = document.querySelector('.viewcorrections-popover .cmp-modal__close');" +
                "      if (closeBtn) { try { closeBtn.click(); } catch(e) {} }" +
                "    }" +
                "    window.__tvcCorrResult = JSON.stringify(out);" +
                "  } catch(e) {}" +
                "  window.__tvcCorrDone = true;" +
                "})();" +
                "return 'STARTED';" +
                "})(" + quoteForJs(targetDatesJson != null ? targetDatesJson : "[]") + ");";
        scraperWebView.evaluateJavascript(collectCorrJs, started -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            mainHandler.postDelayed(() -> pollWeekCorrectionsCompletion(generation, 0, onComplete), 200);
        });
    }

    private void pollWeekCorrectionsCompletion(final int generation, final int attempt, final Runnable onComplete) {
        if (!isSyncRunning || generation != syncGeneration || scraperWebView == null) return;
        scraperWebView.evaluateJavascript("(function(){return window.__tvcCorrDone ? '1' : '0';})()", doneVal -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            boolean done = "1".equals(unquoteJsString(doneVal));
            if (!done && attempt < 24) {
                mainHandler.postDelayed(() -> pollWeekCorrectionsCompletion(generation, attempt + 1, onComplete), 250);
                return;
            }
            scraperWebView.evaluateJavascript("(function(){return window.__tvcCorrResult || '[]';})()", corrJsonVal -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                String corrsStr = unquoteJsString(corrJsonVal);
                if (corrsStr != null && corrsStr.startsWith("[") && corrsStr.length() > 2 && dashboardWebView != null) {
                    dashboardWebView.evaluateJavascript(
                            "if(window.TimecardBridge && window.TimecardBridge.ingestCorrectionsJson){window.TimecardBridge.ingestCorrectionsJson(" + quoteForJs(corrsStr) + ");}",
                            ignored -> {
                                if (isSyncRunning && generation == syncGeneration && onComplete != null) {
                                    onComplete.run();
                                }
                            }
                    );
                } else if (onComplete != null) {
                    onComplete.run();
                }
            });
        });
    }

    private void processNextWeekInQueue(final int currentWeekIndex, final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        if (pendingWeeksQueue.isEmpty()) {
            if (requestedSyncTimeoff) {
                syncTimeOffBank(generation);
            } else {
                CookieManager.getInstance().flush();
                sendFinishToDashboard(
                        true,
                        formatSyncSummaryMessage("Successfully synced " + weeksSyncedCount + " week(s)!"),
                        weeksSyncedCount,
                        false
                );
            }
            return;
        }

        final String nextWeekDate = pendingWeeksQueue.remove(0);
        int pct = Math.min(85, 30 + (int) (((float) currentWeekIndex / Math.max(1, totalWeeksToSync)) * 55));
        sendProgressToDashboard(
                pct,
                "Syncing Week " + (currentWeekIndex + 1) + " of " + totalWeeksToSync,
                "Loading punches for week ending " + nextWeekDate + "...",
                false
        );

        String selectWeekJs = "(function(target){" +
                "var sel = document.querySelector('.timecard-date-dropdown select');" +
                "if(!sel) return 'NO_SELECT';" +
                "sel.value = target;" +
                "sel.dispatchEvent(new Event('change', { bubbles: true }));" +
                "return 'SELECTED';" +
                "})(" + quoteForJs(nextWeekDate) + ");";

        scraperWebView.evaluateJavascript(selectWeekJs, val -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String selRes = val != null ? val.replace("\"", "") : "";
            if ("NO_SELECT".equals(selRes)) {
                pendingWeeksQueue.clear();
                processNextWeekInQueue(currentWeekIndex + 1, generation);
                return;
            }
            waitForSelectedWeekAndIngest(currentWeekIndex, nextWeekDate, 0, generation);
        });
    }

    private void waitForSelectedWeekAndIngest(
            final int currentWeekIndex,
            final String nextWeekDate,
            final int waitAttempt,
            final int generation
    ) {
        if (!isSyncRunning || generation != syncGeneration) return;

        final Runnable proceedToExpandAndIngest = () -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String expandJs = "(function(){" +
                    "try {" +
                    "  var lv = document.querySelector('.list-view');" +
                    "  if (lv && !lv.classList.contains('active')) lv.click();" +
                    "  document.querySelectorAll('tr.timecard-card').forEach(function(r){" +
                    "    if(!r.classList.contains('activeRow')) r.click();" +
                    "  });" +
                    "} catch(e) {}" +
                    "return 'OK';" +
                    "})();";
            scraperWebView.evaluateJavascript(expandJs, v2 -> {
                mainHandler.postDelayed(() -> {
                    if (!isSyncRunning || generation != syncGeneration) return;
                    scraperWebView.evaluateJavascript("(function(){var el = document.querySelector('.timecard-wrapper'); return el ? el.outerHTML : (document.documentElement ? document.documentElement.outerHTML : '');})()", htmlJson -> {
                        if (!isSyncRunning || generation != syncGeneration) return;
                        String rawHtml = unquoteJsString(htmlJson);
                        if (rawHtml != null && rawHtml.contains("timecard-wrapper")) {
                            String bridgeJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.ingestWeekHtml) ? window.TimecardBridge.ingestWeekHtml("
                                    + quoteForJs(rawHtml) + ", "
                                    + quoteForJs(nextWeekDate) + ") : '[]';}catch(e){return '[]';}})()";
                            dashboardWebView.evaluateJavascript(bridgeJs, r -> {
                                if (!isSyncRunning || generation != syncGeneration) return;
                                weeksSyncedCount++;
                                if (rawHtml.contains("view-corrections-btn")) {
                                    collectWeekCorrectionsIfNeeded(generation, nextWeekDate, () -> processNextWeekInQueue(currentWeekIndex + 1, generation));
                                } else {
                                    processNextWeekInQueue(currentWeekIndex + 1, generation);
                                }
                            });
                        } else {
                            weeksFailedCount++;
                            Log.w("TvC", "Failed to read timecard-wrapper for week " + nextWeekDate);
                            processNextWeekInQueue(currentWeekIndex + 1, generation);
                        }
                    });
                }, 120);
            });
        };

        // Event-driven MutationObserver: fires immediately when #tcvLoader hides & shift cards mount (2.5s safety fallback)
        if (pendingWeekReadyFallback != null) {
            mainHandler.removeCallbacks(pendingWeekReadyFallback);
        }
        pendingWeekReadyCallback = proceedToExpandAndIngest;
        pendingWeekReadyFallback = () -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            Runnable cb = pendingWeekReadyCallback;
            pendingWeekReadyCallback = null;
            pendingWeekReadyFallback = null;
            if (cb != null) cb.run();
        };
        mainHandler.postDelayed(pendingWeekReadyFallback, 2500);

        String observeJs = "(function(gen){" +
                "try { if (window.__tvcWeekObs) { window.__tvcWeekObs.disconnect(); window.__tvcWeekObs = null; } } catch(e) {}" +
                "var fired = false;" +
                "var checkReady = function(){" +
                "  if (fired) return true;" +
                "  var loader = document.querySelector('#tcvLoader');" +
                "  var loaderVisible = !!(loader && window.getComputedStyle(loader).display !== 'none');" +
                "  var rows = document.querySelectorAll('tr.timecard-card');" +
                "  if (!loaderVisible && rows.length > 0) {" +
                "    fired = true;" +
                "    try { if (window.__tvcWeekObs) { window.__tvcWeekObs.disconnect(); window.__tvcWeekObs = null; } } catch(e) {}" +
                "    if (window.__tvcObs && window.__tvcObs.onWeekReady) window.__tvcObs.onWeekReady(gen);" +
                "    return true;" +
                "  }" +
                "  return false;" +
                "};" +
                "setTimeout(function(){" +
                "  if (checkReady()) return;" +
                "  var target = document.querySelector('.timecard-wrapper') || document.body;" +
                "  if (!target) return;" +
                "  window.__tvcWeekObs = new MutationObserver(function(){ checkReady(); });" +
                "  window.__tvcWeekObs.observe(target, { childList: true, subtree: true, attributes: true, attributeFilter: ['style', 'class'] });" +
                "}, 140);" +
                "return 'OBSERVING';" +
                "})(" + generation + ");";
        scraperWebView.evaluateJavascript(observeJs, null);
    }

    private void syncTimeOffBank(final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        // 12-hour throttle: skip navigating to Time Off Viewer if already synced recently and populated
        if (dashboardWebView != null) {
            dashboardWebView.evaluateJavascript(
                    "(function(){try{return (window.TimecardBridge && window.TimecardBridge.shouldSkipTimeoffSync) ? window.TimecardBridge.shouldSkipTimeoffSync() : '0';}catch(e){return '0';}})()",
                    skipVal -> {
                        if (!isSyncRunning || generation != syncGeneration) return;
                        if ("1".equals(unquoteJsString(skipVal))) {
                            CookieManager.getInstance().flush();
                            if (requestedMaxWeeks == 0) {
                                startChainedDayforcePaycheckSync(generation);
                            } else {
                                sendFinishToDashboard(
                                        true,
                                        "Successfully synced " + weeksSyncedCount + " week(s)!",
                                        weeksSyncedCount,
                                        false
                                );
                            }
                            return;
                        }
                        runTimeOffBankScrape(generation);
                    }
            );
        } else {
            runTimeOffBankScrape(generation);
        }
    }

    private void runTimeOffBankScrape(final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        sendProgressToDashboard(90, "Time Off Viewer", "Fetching leave balances & Entitlement Bank...", false);
        hidePortalOverlayImmediately(scraperWebView);
        scraperWebView.loadUrl(getTimeoffPortalUrl());

        mainHandler.postDelayed(new Runnable() {
            int retries = 0;
            @Override
            public void run() {
                if (!isSyncRunning || generation != syncGeneration) return;
                scraperWebView.evaluateJavascript(
                        "(function(){var w = document.querySelector('.timeoff-wrapper'); var l = document.querySelector('#tovLoader, #toLoader'); var lv = !!(l && window.getComputedStyle(l).display !== 'none'); return (w && !lv) ? w.outerHTML : '';})()",
                        htmlJson -> {
                            if (!isSyncRunning || generation != syncGeneration) return;
                            String rawHtml = unquoteJsString(htmlJson);
                            if (rawHtml != null && rawHtml.contains("timeoff-wrapper")) {
                                String bridgeJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.ingestTimeoffHtml) ? window.TimecardBridge.ingestTimeoffHtml(" + quoteForJs(rawHtml) + ") : 'ERR';}catch(e){return 'ERR';}})()";
                                dashboardWebView.evaluateJavascript(bridgeJs, r -> {
                                    if (!isSyncRunning || generation != syncGeneration) return;
                                    CookieManager.getInstance().flush();
                                    if (requestedMaxWeeks == 0) {
                                        startChainedDayforcePaycheckSync(generation);
                                    } else {
                                        sendFinishToDashboard(
                                                true,
                                                formatSyncSummaryMessage("Successfully synced " + weeksSyncedCount + " week(s) & Time Off bank!"),
                                                weeksSyncedCount,
                                                false
                                        );
                                    }
                                });
                            } else if (retries < 15) {
                                retries++;
                                mainHandler.postDelayed(this, 600);
                            } else {
                                CookieManager.getInstance().flush();
                                if (requestedMaxWeeks == 0) {
                                    startChainedDayforcePaycheckSync(generation);
                                } else {
                                    sendFinishToDashboard(
                                            true,
                                            "Synced " + weeksSyncedCount + " week(s).",
                                            weeksSyncedCount,
                                            false
                                    );
                                }
                            }
                        }
                );
            }
        }, 1000);
    }

    /**
     * Silently checks after dashboard launch whether any Dayforce paycheck (e.g. a newly posted holiday
     * check that previously returned EMPTY(WAIT)) is still missing its PDF snapshot, and auto-fetches
     * it in the background (throttled to once per 30 minutes) without requiring the user to press Sync.
     */
    private void scheduleSilentMissingSnapshotBackfill() {
        mainHandler.postDelayed(() -> {
            if (isSyncRunning || dashboardWebView == null || !checkCookiesLoggedIn()) return;
            try {
                SharedPreferences prefs = getSharedPreferences(PortalHelper.PREFS_NAME, MODE_PRIVATE);
                long lastRetry = prefs.getLong("last_auto_snap_backfill_ms_v1", 0L);
                if (System.currentTimeMillis() - lastRetry < 30L * 60L * 1000L) return;

                String statsJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.getDayforcePaycheckStatsJson) ? window.TimecardBridge.getDayforcePaycheckStatsJson() : '{}';}catch(e){return '{}';}})()";
                dashboardWebView.evaluateJavascript(statsJs, statsVal -> {
                    if (isSyncRunning || dashboardWebView == null) return;
                    try {
                        JSONObject st = new JSONObject(unquoteJsString(statsVal));
                        int totalDf = st.optInt("total", 0);
                        int withSnap = st.optInt("withSnapshot", 0);
                        int ageDays = st.optInt("latestAgeDays", 9999);
                        boolean missingAnySnap = totalDf > 0 && withSnap < totalDf;
                        boolean dueForNewWeeklyCheck = totalDf > 0 && ageDays > 6;
                        if (!missingAnySnap && !dueForNewWeeklyCheck) return;

                        prefs.edit().putLong("last_auto_snap_backfill_ms_v1", System.currentTimeMillis()).apply();
                        syncGeneration++;
                        final int gen = syncGeneration;
                        isSyncRunning = true;
                        weeksSyncedCount = 0;
        weeksFailedCount = 0;
                        launchChainedDayforceSyncNow(gen, missingAnySnap);
                    } catch (Exception ignored) {}
                });
            } catch (Exception ignored) {}
        }, 6500);
    }

    private void startChainedDayforcePaycheckSync(final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        // Check actual vaulted Dayforce paychecks & snapshots before deciding to skip.
        // Never skip if 0 Dayforce paychecks exist or if any are still missing snapshots.
        if (dashboardWebView != null) {
            String statsJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.getDayforcePaycheckStatsJson) ? window.TimecardBridge.getDayforcePaycheckStatsJson() : '{}';}catch(e){return '{}';}})()";
            dashboardWebView.evaluateJavascript(statsJs, statsVal -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                int totalDf = 0;
                int withSnap = 0;
                int ageDays = 9999;
                try {
                    JSONObject st = new JSONObject(unquoteJsString(statsVal));
                    totalDf = st.optInt("total", 0);
                    withSnap = st.optInt("withSnapshot", 0);
                    ageDays = st.optInt("latestAgeDays", 9999);
                } catch (Exception ignored) {}

                boolean hasCompleteHistory = totalDf > 0 && withSnap >= totalDf;
                if (hasCompleteHistory && !isDayforceHistorySynced()) {
                    markDayforceHistorySynced();
                }
                if (hasCompleteHistory && (isWithinDayforceCooldown() || ageDays <= 6)) {
                    final String skipMsg = "Synced " + weeksSyncedCount + " week(s) & Time Off (paychecks up to date)!";
                    finishDayforceOrChainLegacy(skipMsg, weeksSyncedCount, generation, false);
                    return;
                }
                launchChainedDayforceSyncNow(generation, !hasCompleteHistory);
            });
            return;
        }
        launchChainedDayforceSyncNow(generation, true);
    }

    private boolean forceExpandAllDayforceMonths = false;

    private void launchChainedDayforceSyncNow(final int generation, final boolean expandAllMonths) {
        if (!isSyncRunning || generation != syncGeneration) return;
        forceExpandAllDayforceMonths = expandAllMonths;
        lastDayforceDiag = "";
        armSyncWatchdog(generation, 180_000L);
        if (scraperWebView != null) {
            scraperWebView.stopLoading();
            scraperWebView.getSettings().setUserAgentString(USER_AGENT_DESKTOP);
        }
        hideOverlayKeepLayoutBehindDashboard();
        String msg = expandAllMonths
                ? "Fetching all 2026 paychecks & statement snapshots from Dayforce..."
                : "Checking Dayforce for this week's new paycheck...";
        sendProgressToDashboard(92, "Syncing Paychecks", msg, false);
        scraperWebView.loadUrl(getPaycheckPortalUrl());
        mainHandler.postDelayed(() -> pollForDayforceEarnings(0, generation, false), 900);
    }

    private void pollForDayforceEarnings(final int attempt, final int generation, final boolean hashApplied) {
        if (!isSyncRunning || generation != syncGeneration) return;
        if (attempt > 55) {
            String diagSuffix = (lastDayforceDiag != null && !lastDayforceDiag.isEmpty())
                    ? " (" + lastDayforceDiag + ")"
                    : "";
            if (weeksSyncedCount > 0) {
                CookieManager.getInstance().flush();
                sendFinishToDashboard(
                        true,
                        "Synced " + weeksSyncedCount + " week(s) & Time Off — Dayforce timed out" + diagSuffix + ".",
                        weeksSyncedCount,
                        false
                );
                return;
            }
            sendFinishToDashboard(
                    false,
                    "Timed out loading Dayforce Earnings" + diagSuffix + ". Please make sure you are signed in and try again.",
                    0,
                    !checkCookiesLoggedIn()
            );
            return;
        }

        String checkJs = "(function(){" +
                "try { window.open = function(u){ if (u) window.location.href = u; return window; }; } catch(e) {}" +
                "var href = (window.location.href || '').toLowerCase();" +
                "var host = (window.location.hostname || '').toLowerCase();" +
                "var path = (window.location.pathname || '').toLowerCase();" +
                "var diag = host + path.slice(0, 48);" +
                "var ot = document.querySelector('#onetrust-accept-btn-handler');" +
                "if (ot && ot.offsetParent !== null) { try { ot.click(); } catch(e) {} }" +
                "var rem = document.querySelector('#btnRemindLater, .remindLaterCloseButton');" +
                "if (rem && rem.offsetParent !== null) { try { rem.click(); } catch(e) {} }" +
                "var isDf = host.indexOf('dayforcehcm.com') !== -1 && href.indexOf('/mydayforce/') !== -1;" +
                "if (isDf) {" +
                "  var rows = document.querySelectorAll('#dgrid_0 .dgrid-row');" +
                "  if (rows && rows.length > 0) return 'GRID_READY|' + diag;" +
                "  var splash = document.querySelector('#splashScreen');" +
                "  var splashVis = !!(splash && window.getComputedStyle(splash).display !== 'none' && window.getComputedStyle(splash).visibility !== 'hidden');" +
                "  var hasNav = !!document.querySelector('#earnings-2-anchor, #wallet-earnings-widget-view-earnings-statement');" +
                "  var hasGridBox = !!document.querySelector('#dgrid_0, .EmployeeEarning');" +
                "  return 'ON_DAYFORCE|' + diag + (hasGridBox ? ' [earnings-loading]' : (hasNav ? ' [hub-ready]' : (splashVis ? ' [splash]' : ' [booting]')));" +
                "}" +
                "var kmsi = document.querySelector('#idSIButton9');" +
                "var body = document.body ? (document.body.innerText || '').toLowerCase() : '';" +
                "if (kmsi && (document.querySelector('#KmsiDescription') || body.indexOf('stay signed in?') !== -1) && kmsi.offsetParent !== null) {" +
                "  kmsi.click(); return 'BYPASS_KMSI|' + diag;" +
                "}" +
                "if (path.indexOf('view-paycheck-dayforce') !== -1) {" +
                "  var dfLinks = Array.from(document.querySelectorAll('a[href], button, [role=\"button\"]'));" +
                "  for (var i = 0; i < dfLinks.length; i++) {" +
                "    var el = dfLinks[i];" +
                "    var lh = (el.href || '').toLowerCase();" +
                "    var lt = (el.innerText || '').trim().toLowerCase();" +
                "    var isMatch = (lh.indexOf('dayforcehcm.com') !== -1 || lh.indexOf('mydayforce') !== -1 || lh.indexOf('saml') !== -1 || lh.indexOf('sso') !== -1 || lh.indexOf('payroll') !== -1);" +
                "    var isTextMatch = (lt === 'view paycheck' || lt === 'dayforce' || lt.indexOf('go to dayforce') !== -1 || lt.indexOf('launch') !== -1 || lt.indexOf('access dayforce') !== -1 || lt.indexOf('open dayforce') !== -1 || lt.indexOf('view my paycheck') !== -1 || lt.indexOf('my pay') !== -1);" +
                "    if ((isMatch || isTextMatch) && el.offsetParent !== null) {" +
                "      if (el.tagName === 'A' && el.href && el.href.indexOf('javascript:') !== 0) {" +
                "        el.removeAttribute('target');" +
                "        window.location.href = el.href;" +
                "      } else {" +
                "        el.click();" +
                "      }" +
                "      return 'LAUNCHING_DF|' + diag;" +
                "    }" +
                "  }" +
                "}" +
                "if (href.indexOf('login.microsoftonline.com') !== -1 || path.indexOf('/welcome') !== -1 || document.querySelector('input[name=\"loginfmt\"], input[type=\"password\"]')) {" +
                "  return 'LOGIN|' + diag;" +
                "}" +
                "return 'WAITING|' + diag;" +
                "})();";

        final AtomicBoolean dfAnswered = new AtomicBoolean(false);
        final Runnable dfFallback = () -> {
            if (!dfAnswered.compareAndSet(false, true)) return;
            if (!isSyncRunning || generation != syncGeneration) return;
            pollForDayforceEarnings(attempt + 1, generation, hashApplied);
        };
        mainHandler.postDelayed(dfFallback, 3500);

        scraperWebView.evaluateJavascript(checkJs, val -> {
            if (!dfAnswered.compareAndSet(false, true)) return;
            mainHandler.removeCallbacks(dfFallback);
            if (!isSyncRunning || generation != syncGeneration) return;
            String raw = val != null ? val.replace("\"", "") : "WAITING|";
            String[] parts = raw.split("\\|", 2);
            String state = parts[0];
            if (parts.length > 1 && !parts[1].isEmpty()) {
                lastDayforceDiag = state + " @ " + parts[1];
            }
            if ("GRID_READY".equals(state)) {
                if (!forceExpandAllDayforceMonths && isDayforceHistorySynced()) {
                    sendProgressToDashboard(93, "Checking Latest Paycheck", "Scanning newest month on Dayforce...", false);
                    // Ensure at least the newest month is expanded if all rows are collapsed
                    String expandTopJs = "(function(){" +
                            "var hasLink = document.querySelector('#dgrid_0 button.linkButtonClass');" +
                            "if (hasLink) return 'READY';" +
                            "var firstBtn = document.querySelector('#dgrid_0 .dgrid-row.dgrid-collapsableRow button.dgrid-cell-tree-button');" +
                            "if (firstBtn) { firstBtn.click(); return 'EXPANDED_TOP'; }" +
                            "return 'READY';" +
                            "})();";
                    scraperWebView.evaluateJavascript(expandTopJs, r -> {
                        mainHandler.postDelayed(() -> ingestDayforceGridAndDetails(generation), 450);
                    });
                } else {
                    sendProgressToDashboard(45, "Expanding Months", "Expanding all 12 months of 2026 pay statements...", false);
                    expandDayforceMonthsAndIngest(0, generation);
                }
            } else if ("ON_DAYFORCE".equals(state)) {
                hideOverlayKeepLayoutBehindDashboard();
                boolean isHubReady = lastDayforceDiag.contains("[hub-ready]");
                boolean isEarningsLoading = lastDayforceDiag.contains("[earnings-loading]");
                if (isEarningsLoading) {
                    sendProgressToDashboard(38, "Loading Earnings Grid", "Waiting for pay statements table to load...", false);
                } else if (isHubReady || (!hashApplied && attempt >= 3) || (attempt % 4 == 3)) {
                    sendProgressToDashboard(32, "Opening Earnings", "Navigating to Dayforce Earnings statements...", false);
                    String navToEarningsJs = "(function(h){" +
                            "var directBtn = document.querySelector('#earnings-2-anchor, #wallet-earnings-widget-view-earnings-statement');" +
                            "if (directBtn) { directBtn.click(); return 'CLICKED_DIRECT'; }" +
                            "var els = Array.from(document.querySelectorAll('a, button, [role=\"button\"]'));" +
                            "for (var i = 0; i < els.length; i++) {" +
                            "  var t = (els[i].innerText || '').trim().toLowerCase();" +
                            "  if (t === 'earnings' || t === 'view earnings statement') { els[i].click(); return 'CLICKED_TEXT'; }" +
                            "}" +
                            "if (window.location.hash !== h) {" +
                            "  window.location.hash = h;" +
                            "  try { window.dispatchEvent(new HashChangeEvent('hashchange')); } catch(e) {}" +
                            "  return 'SET_HASH';" +
                            "}" +
                            "return 'NOOP';" +
                            "})(" + quoteForJs(PortalHelper.DAYFORCE_EARNINGS_HASH) + ");";
                    scraperWebView.evaluateJavascript(navToEarningsJs, null);
                }
                mainHandler.postDelayed(() -> pollForDayforceEarnings(attempt + 1, generation, true), 800);
            } else if ("LAUNCHING_DF".equals(state)) {
                sendProgressToDashboard(22, "Launching Dayforce", "Redirecting to Dayforce payroll portal...", false);
                mainHandler.postDelayed(() -> pollForDayforceEarnings(attempt + 1, generation, false), 1000);
            } else if ("LOGIN".equals(state)) {
                if (attempt < 8) {
                    mainHandler.postDelayed(() -> pollForDayforceEarnings(attempt + 1, generation, hashApplied), 700);
                } else {
                    setAuthenticatedFlag(false);
                    sendFinishToDashboard(false, "Session expired. Please tap Log In first before syncing paychecks.", 0, true);
                }
            } else {
                mainHandler.postDelayed(() -> pollForDayforceEarnings(attempt + 1, generation, hashApplied), 700);
            }
        });
    }

    private void expandDayforceMonthsAndIngest(final int expandPass, final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        String sweepJs = "(function(pass){" +
                "var g = document.querySelector('#dgrid_0');" +
                "var sc = document.querySelector('#dgrid_0 .dgrid-scroller');" +
                "if (pass === 0) {" +
                "  window.__tvcHarvestedMap = {};" +
                "  if (sc) sc.scrollTop = 0;" +
                "}" +
                "if (!window.__tvcHarvestedMap) window.__tvcHarvestedMap = {};" +
                "var allRows = document.querySelectorAll('#dgrid_0 .dgrid-row');" +
                "for (var r = 0; r < allRows.length; r++) {" +
                "  var row = allRows[r];" +
                "  if (row.querySelector('.field-PayDateDisplay')) {" +
                "    var key = row.id || (row.textContent || '').trim().slice(0, 120);" +
                "    if (key) window.__tvcHarvestedMap[key] = row.outerHTML;" +
                "  }" +
                "}" +
                "var cRows = document.querySelectorAll('#dgrid_0 .dgrid-row.dgrid-collapsableRow');" +
                "var clicked = 0;" +
                "for (var i = 0; i < cRows.length; i++) {" +
                "  var collapsed = cRows[i].querySelector('.dgrid-expando-icon.ui-icon-triangle-1-e');" +
                "  var btn = cRows[i].querySelector('button.dgrid-cell-tree-button');" +
                "  if (collapsed && btn) { btn.click(); clicked++; }" +
                "}" +
                "if (clicked > 0) return 'EXPANDED';" +
                "if (sc && (sc.scrollTop + sc.clientHeight + 8) < sc.scrollHeight) {" +
                "  var step = Math.max(180, Math.floor(sc.clientHeight * 0.65));" +
                "  var prev = sc.scrollTop;" +
                "  sc.scrollTop = Math.min(sc.scrollHeight, sc.scrollTop + step);" +
                "  if (sc.scrollTop > prev) return 'SCROLLED';" +
                "}" +
                "if (sc) sc.scrollTop = 0;" +
                "return 'DONE';" +
                "})(" + expandPass + ");";

        scraperWebView.evaluateJavascript(sweepJs, statusVal -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String st = statusVal != null ? statusVal.replace("\"", "").trim() : "DONE";
            if (!"DONE".equals(st) && expandPass < 28) {
                int delay = "EXPANDED".equals(st) ? 380 : 240;
                mainHandler.postDelayed(() -> expandDayforceMonthsAndIngest(expandPass + 1, generation), delay);
                return;
            }
            mainHandler.postDelayed(() -> ingestDayforceGridAndDetails(generation), 250);
        });
    }

    private void ingestDayforceGridAndDetails(final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        // Use full harvested rows across all virtualized scroll windows when available, falling back to #dgrid_0 subtree
        String grabGridJs = "(function(){" +
                "var m = window.__tvcHarvestedMap;" +
                "if (m) {" +
                "  var keys = Object.keys(m);" +
                "  if (keys.length > 0) {" +
                "    var out = '<div id=\"dgrid_0\">';" +
                "    for (var i = 0; i < keys.length; i++) out += m[keys[i]];" +
                "    out += '</div>';" +
                "    window.__tvcHarvestedMap = null;" +
                "    return out;" +
                "  }" +
                "}" +
                "var g = document.querySelector('#dgrid_0');" +
                "return g ? g.outerHTML : (document.documentElement ? document.documentElement.outerHTML : '');" +
                "})()";
        scraperWebView.evaluateJavascript(grabGridJs, htmlJson -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String rawHtml = unquoteJsString(htmlJson);
            String bridgeJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.ingestPaychecksHtml) ? window.TimecardBridge.ingestPaychecksHtml("
                    + quoteForJs(rawHtml) + ") : '[]';}catch(e){return '[]';}})()";
            dashboardWebView.evaluateJavascript(bridgeJs, stmtsJson -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                final String cleanAll = unquoteJsString(stmtsJson);
                int maxDetails = forceExpandAllDayforceMonths ? 30 : 4;
                String filterJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.filterMissingPaycheckDetailIdsJson) ? window.TimecardBridge.filterMissingPaycheckDetailIdsJson("
                        + quoteForJs(cleanAll) + ", " + maxDetails + ") : " + quoteForJs(cleanAll) + ";}catch(e){return '[]';}})()";
                dashboardWebView.evaluateJavascript(filterJs, missingJson -> {
                    if (!isSyncRunning || generation != syncGeneration) return;
                    try {
                        JSONArray allArr = new JSONArray(cleanAll);
                        JSONArray neededArr = new JSONArray(unquoteJsString(missingJson));
                        if (neededArr.length() == 0) {
                            String doneMsg = weeksSyncedCount > 0
                                    ? "Synced " + weeksSyncedCount + " week(s), Time Off & paychecks (up to date)!"
                                    : "All " + allArr.length() + " paychecks up to date!";
                            finishDayforceOrChainLegacy(doneMsg, Math.max(weeksSyncedCount, allArr.length()), generation, allArr.length() > 0);
                            return;
                        }
                        sendProgressToDashboard(94, "Statements Loaded", "Fetching " + neededArr.length() + " paycheck snapshot(s) & breakdown(s)...", false);
                        lastSnapDiag = "";
                        fetchDayforceStatementDetail(neededArr, 0, neededArr.length(), 0, 0, generation);
                    } catch (Exception e) {
                        CookieManager.getInstance().flush();
                        sendFinishToDashboard(true, "Paychecks synced!", 0, false);
                    }
                });
            });
        });
    }

    private void fetchDayforceStatementDetail(
            final JSONArray statements,
            final int idx,
            final int maxDetails,
            final int detailsFetched,
            final int snapshotsCaptured,
            final int generation
    ) {
        if (!isSyncRunning || generation != syncGeneration) return;
        if (idx >= maxDetails) {
            String snapInfo = snapshotsCaptured + "/" + maxDetails + " snapshots"
                    + (snapshotsCaptured == 0 && !lastSnapDiag.isEmpty() ? " [" + lastSnapDiag + "]" : "");
            String doneMsg = weeksSyncedCount > 0
                    ? "Synced " + weeksSyncedCount + " week(s), Time Off & " + statements.length() + " paychecks (" + snapInfo + ")!"
                    : "Synced " + statements.length() + " paychecks (" + snapInfo + ")!";
            finishDayforceOrChainLegacy(doneMsg, Math.max(weeksSyncedCount, statements.length()), generation, detailsFetched > 0 || snapshotsCaptured > 0);
            return;
        }

        JSONObject stmt = statements.optJSONObject(idx);
        if (stmt == null) {
            fetchDayforceStatementDetail(statements, idx + 1, maxDetails, detailsFetched, snapshotsCaptured, generation);
            return;
        }
        final String stmtId = stmt.optString("statement_id", "");
        final String payDate = stmt.optString("pay_date", "");
        final String checkType = stmt.optString("check_type", "Normal");

        // Re-arm per-statement watchdog so multi-check backfills never time out while actively progressing
        armSyncWatchdog(generation, 65_000L);

        int pct = Math.min(94, 60 + (int) (((float) (idx + 1) / Math.max(1, maxDetails)) * 32));
        String snapCountLabel = snapshotsCaptured > 0 ? (" • " + snapshotsCaptured + " snap") : "";
        String diagSuffix = !lastSnapDiag.isEmpty() ? (" • last: " + lastSnapDiag) : "";
        sendProgressToDashboard(
                pct,
                "Statement " + (idx + 1) + " of " + maxDetails + snapCountLabel,
                "Capturing PDF & breakdown for " + payDate + diagSuffix,
                false
        );

        String clickJs = "(function(id, isoDate, cType){" +
                "var targetUsDate = '', targetUsDateShort = '', targetType = (cType || 'normal').trim().toLowerCase();" +
                "var dm = String(isoDate || '').match(/^(\\d{4})-(\\d{2})-(\\d{2})$/);" +
                "if (dm) { targetUsDate = dm[2] + '/' + dm[3] + '/' + dm[1]; targetUsDateShort = parseInt(dm[2],10) + '/' + parseInt(dm[3],10) + '/' + dm[1]; }" +
                "try {" +
                "  window.__tvcCapturedPdfB64 = '';" +
                "  var prevPg = document.querySelector('.pdf-page-container');" +
                "  window.__tvcPrevPdfPageId = prevPg ? (prevPg.id || '') : '';" +
                "  if (!window.__tvcPdfHookInstalled) {" +
                "    window.__tvcPdfHookInstalled = true;" +
                "    function bufToB64IfPdf(buf) {" +
                "      try {" +
                "        var u8 = new Uint8Array(buf);" +
                "        if (u8.length > 200 && u8[0]===0x25 && u8[1]===0x50 && u8[2]===0x44 && u8[3]===0x46 && u8[4]===0x2D) {" +
                "          var bin = '';" +
                "          for (var i = 0; i < u8.length; i += 8192) {" +
                "            bin += String.fromCharCode.apply(null, u8.subarray(i, Math.min(i + 8192, u8.length)));" +
                "          }" +
                "          window.__tvcCapturedPdfB64 = btoa(bin);" +
                "        }" +
                "      } catch(e) {}" +
                "    }" +
                "    function blobToB64IfPdf(blob) {" +
                "      try {" +
                "        if (!blob || blob.size < 200) return;" +
                "        var fr = new FileReader();" +
                "        fr.onload = function(){ if (fr.result) bufToB64IfPdf(fr.result); };" +
                "        fr.readAsArrayBuffer(blob);" +
                "      } catch(e) {}" +
                "    }" +
                "    function textScanPdfB64(txt) {" +
                "      try {" +
                "        if (!txt || txt.indexOf('JVBERi0') === -1) return;" +
                "        var m = txt.match(/JVBERi0[A-Za-z0-9+\\/=]{200,}/);" +
                "        if (m && m[0]) window.__tvcCapturedPdfB64 = m[0];" +
                "      } catch(e) {}" +
                "    }" +
                "    if (window.URL && window.URL.createObjectURL) {" +
                "      var origCreateUrl = window.URL.createObjectURL.bind(window.URL);" +
                "      window.URL.createObjectURL = function(obj) {" +
                "        try { if (obj instanceof Blob) blobToB64IfPdf(obj); } catch(e) {}" +
                "        return origCreateUrl(obj);" +
                "      };" +
                "    }" +
                "    if (window.fetch) {" +
                "      var origFetch = window.fetch.bind(window);" +
                "      window.fetch = function() {" +
                "        return origFetch.apply(window, arguments).then(function(resp) {" +
                "          try {" +
                "            var ct = (resp.headers && resp.headers.get('content-type') || '').toLowerCase();" +
                "            if (ct.indexOf('pdf') !== -1 || ct.indexOf('octet-stream') !== -1) {" +
                "              resp.clone().arrayBuffer().then(bufToB64IfPdf).catch(function(){});" +
                "            } else if (ct.indexOf('json') !== -1 || ct.indexOf('text') !== -1) {" +
                "              resp.clone().text().then(textScanPdfB64).catch(function(){});" +
                "            }" +
                "          } catch(e) {}" +
                "          return resp;" +
                "        });" +
                "      };" +
                "    }" +
                "    var origXhrSend = XMLHttpRequest.prototype.send;" +
                "    XMLHttpRequest.prototype.send = function() {" +
                "      try {" +
                "        this.addEventListener('load', function() {" +
                "          try {" +
                "            var rt = this.responseType || '';" +
                "            if (rt === 'arraybuffer' && this.response) bufToB64IfPdf(this.response);" +
                "            else if (rt === 'blob' && this.response) blobToB64IfPdf(this.response);" +
                "            else if ((rt === '' || rt === 'text') && typeof this.responseText === 'string') textScanPdfB64(this.responseText);" +
                "          } catch(e) {}" +
                "        });" +
                "      } catch(e) {}" +
                "      return origXhrSend.apply(this, arguments);" +
                "    };" +
                "  }" +
                "} catch(e) {}" +
                "var findAndClick = function() {" +
                "  var btns = document.querySelectorAll('#dgrid_0 button.linkButtonClass');" +
                "  for (var i = 0; i < btns.length; i++) {" +
                "    if (id && (btns[i].textContent || '').indexOf(id) !== -1) {" +
                "      try { btns[i].scrollIntoView({block:'center'}); } catch(eS) {}" +
                "      btns[i].click(); return 'CLICKED';" +
                "    }" +
                "  }" +
                "  if (targetUsDate) {" +
                "    var rows = document.querySelectorAll('#dgrid_0 .dgrid-row');" +
                "    for (var r = 0; r < rows.length; r++) {" +
                "      var pdEl = rows[r].querySelector('.field-PayDateDisplay');" +
                "      var pdTxt = pdEl ? (pdEl.textContent || '').trim() : '';" +
                "      if (pdTxt && (pdTxt === targetUsDate || pdTxt === targetUsDateShort)) {" +
                "        var ctEl = rows[r].querySelector('.field-CheckType');" +
                "        var ctTxt = ctEl ? (ctEl.textContent || '').trim().toLowerCase() : 'normal';" +
                "        if (!targetType || ctTxt === targetType) {" +
                "          var b = rows[r].querySelector('button.linkButtonClass');" +
                "          if (b) { try { b.scrollIntoView({block:'center'}); } catch(eS2) {} b.click(); return 'CLICKED'; }" +
                "        }" +
                "      }" +
                "    }" +
                "  }" +
                "  return 'NOT_FOUND';" +
                "};" +
                "return findAndClick();" +
                "})(" + quoteForJs(stmtId) + "," + quoteForJs(payDate) + "," + quoteForJs(checkType) + ");";

        findAndClickDayforceStatementButton(clickJs, statements, idx, maxDetails, detailsFetched, snapshotsCaptured, stmtId, payDate, checkType, 0, generation);
    }

    private void findAndClickDayforceStatementButton(
            final String clickJs,
            final JSONArray statements,
            final int idx,
            final int maxDetails,
            final int detailsFetched,
            final int snapshotsCaptured,
            final String stmtId,
            final String payDate,
            final String checkType,
            final int scrollStep,
            final int generation
    ) {
        if (!isSyncRunning || generation != syncGeneration) return;
        scraperWebView.evaluateJavascript(clickJs, clickRes -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String resStr = clickRes != null ? clickRes.replace("\"", "") : "";
            if ("CLICKED".equals(resStr)) {
                captureDayforceStatementCanvasThenSummary(statements, idx, maxDetails, detailsFetched, snapshotsCaptured, stmtId, payDate, checkType, 0, generation);
                return;
            }
            if (scrollStep < 18) {
                // Overlap-safe 65%-viewport pixel stepping across #dgrid_0 .dgrid-scroller so zero virtualized rows are ever jumped over
                String scrollAndExpandJs = "(function(stepIdx){" +
                        "var sc = document.querySelector('#dgrid_0 .dgrid-scroller');" +
                        "var moved = false;" +
                        "if (sc) {" +
                        "  if (stepIdx === 0) {" +
                        "    sc.scrollTop = 0; moved = true;" +
                        "  } else {" +
                        "    var prev = sc.scrollTop;" +
                        "    var delta = Math.max(180, Math.floor(sc.clientHeight * 0.65));" +
                        "    sc.scrollTop = Math.min(sc.scrollHeight, sc.scrollTop + delta);" +
                        "    moved = (sc.scrollTop > prev);" +
                        "  }" +
                        "}" +
                        "var rows = document.querySelectorAll('#dgrid_0 .dgrid-row.dgrid-collapsableRow');" +
                        "var clicked = 0;" +
                        "for (var i = 0; i < rows.length; i++) {" +
                        "  var collapsed = rows[i].querySelector('.dgrid-expando-icon.ui-icon-triangle-1-e');" +
                        "  var btn = rows[i].querySelector('button.dgrid-cell-tree-button');" +
                        "  if (collapsed && btn) { btn.click(); clicked++; }" +
                        "}" +
                        "if (clicked > 0) return 'EXPANDED';" +
                        "return moved ? 'SCROLLED' : 'AT_END';" +
                        "})(" + scrollStep + ");";
                scraperWebView.evaluateJavascript(scrollAndExpandJs, r -> {
                    String st = r != null ? r.replace("\"", "").trim() : "AT_END";
                    if ("AT_END".equals(st) && scrollStep > 0) {
                        lastSnapDiag = "BTN_NOT_FOUND:" + stmtId;
                        fetchDayforceStatementDetail(statements, idx + 1, maxDetails, detailsFetched, snapshotsCaptured, generation);
                        return;
                    }
                    int nextStep = "EXPANDED".equals(st) ? scrollStep : (scrollStep + 1);
                    int delay = "EXPANDED".equals(st) ? 350 : 240;
                    mainHandler.postDelayed(() -> findAndClickDayforceStatementButton(
                            clickJs, statements, idx, maxDetails, detailsFetched, snapshotsCaptured,
                            stmtId, payDate, checkType, nextStep, generation
                    ), delay);
                });
                return;
            }
            lastSnapDiag = "BTN_NOT_FOUND:" + stmtId;
            fetchDayforceStatementDetail(statements, idx + 1, maxDetails, detailsFetched, snapshotsCaptured, generation);
        });
    }

    private void captureDayforceStatementCanvasThenSummary(
            final JSONArray statements,
            final int idx,
            final int maxDetails,
            final int detailsFetched,
            final int snapshotsCaptured,
            final String stmtId,
            final String payDate,
            final String checkType,
            final int waitPass,
            final int generation
    ) {
        mainHandler.postDelayed(() -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String captureCanvasJs = "(function(wp){" +
                    "try {" +
                    "  var tabs = Array.from(document.querySelectorAll('.slideOutPanel .dijitTab, .slideOutPanel [role=\"tab\"]'));" +
                    "  for (var t = 0; t < tabs.length; t++) {" +
                    "    var tt = (tabs[t].innerText || '').trim().toLowerCase();" +
                    "    if (tt.indexOf('statement') !== -1 || tt.indexOf('earnings') !== -1) {" +
                    "      var isSel = tabs[t].getAttribute('aria-selected') === 'true' || tabs[t].classList.contains('dijitTabChecked');" +
                    "      if (!isSel) { var lbl = tabs[t].querySelector('.tabLabel'); if (lbl) lbl.click(); tabs[t].click(); return 'SWITCHED_TO_STATEMENT'; }" +
                    "      break;" +
                    "    }" +
                    "  }" +
                    "  var curPg = document.querySelector('.pdf-page-container');" +
                    "  var curPgId = curPg ? (curPg.id || '') : '';" +
                    "  if (window.__tvcPrevPdfPageId && curPgId && curPgId === window.__tvcPrevPdfPageId && wp < 6) {" +
                    "    return 'WAIT';" +
                    "  }" +
                    "  var canvases = Array.from(document.querySelectorAll('[data-testid=\"employee-earning-pdf-viewer-pdf-canvas-container\"] canvas.pdf-page-canvas, canvas.pdf-page-canvas, .pdf-canvas-container canvas, .EarningStatement canvas, #SlideOutPanel_2 canvas, .slideOutPanel canvas')).filter(function(c){ return c.width > 120 && c.height > 120; });" +
                    "  if (!canvases || canvases.length === 0) {" +
                    "    var iframes = document.querySelectorAll('#SlideOutPanel_2 iframe, .slideOutPanel iframe');" +
                    "    for (var f = 0; f < iframes.length; f++) {" +
                    "      try {" +
                    "        var doc = iframes[f].contentDocument;" +
                    "        if (doc) {" +
                    "          var fc = Array.from(doc.querySelectorAll('canvas')).filter(function(c){ return c.width > 120 && c.height > 120; });" +
                    "          if (fc.length > 0) { canvases = fc; break; }" +
                    "        }" +
                    "      } catch(e3) {}" +
                    "    }" +
                    "  }" +
                    "  if (canvases && canvases.length > 0) {" +
                    "    var maxW = 780;" +
                    "    var totalH = 0;" +
                    "    var drawList = [];" +
                    "    for (var i = 0; i < Math.min(canvases.length, 3); i++) {" +
                    "      var c = canvases[i];" +
                    "      var scale = c.width > maxW ? (maxW / c.width) : 1;" +
                    "      var w = Math.round(c.width * scale);" +
                    "      var h = Math.round(c.height * scale);" +
                    "      drawList.push({ c: c, w: w, h: h });" +
                    "      totalH += h;" +
                    "    }" +
                    "    if (totalH > 0) {" +
                    "      var outW = drawList.reduce(function(m, item){ return Math.max(m, item.w); }, 0);" +
                    "      var out = document.createElement('canvas');" +
                    "      out.width = outW;" +
                    "      out.height = totalH;" +
                    "      var ctx = out.getContext('2d');" +
                    "      ctx.fillStyle = '#ffffff';" +
                    "      ctx.fillRect(0, 0, outW, totalH);" +
                    "      var y = 0;" +
                    "      for (var j = 0; j < drawList.length; j++) {" +
                    "        ctx.drawImage(drawList[j].c, 0, y, drawList[j].w, drawList[j].h);" +
                    "        y += drawList[j].h;" +
                    "      }" +
                    "      var hasInk = false;" +
                    "      try {" +
                    "        var sample = ctx.getImageData(0, 0, outW, Math.min(totalH, 600)).data;" +
                    "        for (var p = 0; p < sample.length; p += 64) {" +
                    "          if (sample[p] < 245 || sample[p + 1] < 245 || sample[p + 2] < 245) { hasInk = true; break; }" +
                    "        }" +
                    "      } catch(e2) { hasInk = true; }" +
                    "      if (hasInk) {" +
                    "        return out.toDataURL('image/jpeg', 0.64);" +
                    "      }" +
                    "    }" +
                    "  }" +
                    "  if (wp >= 5 && window.__tvcCapturedPdfB64 && window.__tvcCapturedPdfB64.length > 200 && window.__tvcCapturedPdfB64.length < 1500000) {" +
                    "    var pdfOut = 'PDF:' + window.__tvcCapturedPdfB64;" +
                    "    window.__tvcCapturedPdfB64 = '';" +
                    "    return pdfOut;" +
                    "  }" +
                    "  return 'WAIT';" +
                    "} catch(e) { return 'ERR:' + String(e); }" +
                    "})(" + waitPass + ");";

            final AtomicBoolean capAnswered = new AtomicBoolean(false);
            final Runnable capFallback = () -> {
                if (!capAnswered.compareAndSet(false, true)) return;
                if (!isSyncRunning || generation != syncGeneration) return;
                if (waitPass < 22) {
                    captureDayforceStatementCanvasThenSummary(statements, idx, maxDetails, detailsFetched, snapshotsCaptured, stmtId, payDate, checkType, waitPass + 1, generation);
                } else {
                    lastSnapDiag = "EVAL_TIMEOUT";
                    pollDayforceSummaryReadyAndIngest(statements, idx, maxDetails, detailsFetched, snapshotsCaptured, stmtId, payDate, checkType, "", 0, generation);
                }
            };
            mainHandler.postDelayed(capFallback, 4500);

            scraperWebView.evaluateJavascript(captureCanvasJs, imgVal -> {
                if (!capAnswered.compareAndSet(false, true)) return;
                mainHandler.removeCallbacks(capFallback);
                if (!isSyncRunning || generation != syncGeneration) return;
                String capturedImg = unquoteJsString(imgVal);
                if (("WAIT".equals(capturedImg) || "SWITCHED_TO_STATEMENT".equals(capturedImg)) && waitPass < 22) {
                    captureDayforceStatementCanvasThenSummary(statements, idx, maxDetails, detailsFetched, snapshotsCaptured, stmtId, payDate, checkType, waitPass + 1, generation);
                    return;
                }
                String resolvedImg = "";
                if (capturedImg != null && capturedImg.startsWith("data:image/")) {
                    resolvedImg = capturedImg;
                    lastSnapDiag = "CANVAS " + Math.max(1, resolvedImg.length() / 1024) + "KB";
                } else if (capturedImg != null && capturedImg.startsWith("PDF:")) {
                    resolvedImg = renderPdfBase64ToJpegDataUrl(capturedImg.substring(4));
                    if (!resolvedImg.isEmpty()) lastSnapDiag = "PDF " + Math.max(1, resolvedImg.length() / 1024) + "KB";
                }
                if (resolvedImg.isEmpty()) {
                    // Fallback: capture native Android Bitmap of scraperWebView cropped to the Statement viewer panel
                    resolvedImg = captureScraperWebViewStatementBitmap();
                    if (!resolvedImg.isEmpty()) {
                        lastSnapDiag = "BMP " + Math.max(1, resolvedImg.length() / 1024) + "KB";
                    } else {
                        lastSnapDiag = "EMPTY(" + (capturedImg != null ? capturedImg.substring(0, Math.min(20, capturedImg.length())) : "null") + ")";
                    }
                }
                final String finalImg = resolvedImg;
                final int nextSnaps = snapshotsCaptured + (!finalImg.isEmpty() ? 1 : 0);
                // Now switch to 'Summary' tab for structured HTML breakdown
                String clickSummaryTabJs = "(function(){" +
                        "var tabs = Array.from(document.querySelectorAll('.slideOutPanel .dijitTab, .slideOutPanel [role=\"tab\"], .EarningStatement .dijitTab'));" +
                        "for (var i = 0; i < tabs.length; i++) {" +
                        "  var txt = (tabs[i].innerText || '').trim().toLowerCase();" +
                        "  if (txt.indexOf('summary') !== -1) { var lbl = tabs[i].querySelector('.tabLabel'); if (lbl) lbl.click(); tabs[i].click(); return 'SUMMARY_CLICKED'; }" +
                        "}" +
                        "return 'NO_TAB';" +
                        "})();";
                scraperWebView.evaluateJavascript(clickSummaryTabJs, tabRes -> {
                    pollDayforceSummaryReadyAndIngest(statements, idx, maxDetails, detailsFetched, nextSnaps, stmtId, payDate, checkType, finalImg, 0, generation);
                });
            });
        }, waitPass == 0 ? 650 : 450);
    }

    /**
     * Renders raw Dayforce PDF bytes (Base64) directly via Android's built-in PdfRenderer
     * into a crisp JPEG data URL (up to 2 pages stacked vertically at 960px width).
     */
    private String renderPdfBase64ToJpegDataUrl(String pdfB64) {
        if (pdfB64 == null || pdfB64.trim().isEmpty()) return "";
        File tmpPdf = null;
        try {
            byte[] pdfBytes = android.util.Base64.decode(pdfB64.trim(), android.util.Base64.DEFAULT);
            if (pdfBytes == null || pdfBytes.length < 200) return "";
            tmpPdf = File.createTempFile("tvc_stmt_", ".pdf", getCacheDir());
            try (FileOutputStream fos = new FileOutputStream(tmpPdf, false)) {
                fos.write(pdfBytes);
                fos.flush();
            }
            try (android.os.ParcelFileDescriptor pfd = android.os.ParcelFileDescriptor.open(tmpPdf, android.os.ParcelFileDescriptor.MODE_READ_ONLY);
                 android.graphics.pdf.PdfRenderer renderer = new android.graphics.pdf.PdfRenderer(pfd)) {
                int pageCount = Math.min(renderer.getPageCount(), 2);
                if (pageCount <= 0) return "";
                List<android.graphics.Bitmap> renderedPages = new ArrayList<>();
                int targetW = 780;
                int totalH = 0;
                try {
                    for (int i = 0; i < pageCount; i++) {
                        try (android.graphics.pdf.PdfRenderer.Page page = renderer.openPage(i)) {
                            int pw = Math.max(1, page.getWidth());
                            int ph = Math.max(1, page.getHeight());
                            int outW = targetW;
                            int outH = Math.max(1, Math.round(ph * (targetW / (float) pw)));
                            android.graphics.Bitmap bmp = android.graphics.Bitmap.createBitmap(outW, outH, android.graphics.Bitmap.Config.ARGB_8888);
                            bmp.eraseColor(Color.WHITE);
                            page.render(bmp, null, null, android.graphics.pdf.PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
                            renderedPages.add(bmp);
                            totalH += outH;
                        }
                    }
                    if (renderedPages.isEmpty() || totalH <= 0) return "";
                    android.graphics.Bitmap combined = android.graphics.Bitmap.createBitmap(targetW, totalH, android.graphics.Bitmap.Config.ARGB_8888);
                    android.graphics.Canvas canvas = new android.graphics.Canvas(combined);
                    canvas.drawColor(Color.WHITE);
                    int y = 0;
                    for (android.graphics.Bitmap pg : renderedPages) {
                        canvas.drawBitmap(pg, 0, y, null);
                        y += pg.getHeight();
                    }
                    ByteArrayOutputStream baos = new ByteArrayOutputStream();
                    combined.compress(android.graphics.Bitmap.CompressFormat.JPEG, 72, baos);
                    combined.recycle();
                    String b64 = android.util.Base64.encodeToString(baos.toByteArray(), android.util.Base64.NO_WRAP);
                    return b64.isEmpty() ? "" : ("data:image/jpeg;base64," + b64);
                } finally {
                    for (android.graphics.Bitmap pg : renderedPages) {
                        try { pg.recycle(); } catch (Exception ignored) {}
                    }
                }
            }
        } catch (Exception ignored) {
            return "";
        } finally {
            if (tmpPdf != null && tmpPdf.exists()) {
                try { tmpPdf.delete(); } catch (Exception ignored) {}
            }
        }
    }

    /**
     * Native Android Bitmap fallback for capturing Dayforce's rendered paycheck statement
     * when PDF.js canvas toDataURL is unavailable or cross-origin tainted.
     */
    private String captureScraperWebViewStatementBitmap() {
        try {
            if (scraperWebView == null) return "";
            int w = scraperWebView.getWidth();
            int h = scraperWebView.getHeight();
            if (w < 120 || h < 120) return "";
            android.graphics.Bitmap full = android.graphics.Bitmap.createBitmap(w, h, android.graphics.Bitmap.Config.ARGB_8888);
            android.graphics.Canvas c = new android.graphics.Canvas(full);
            c.drawColor(Color.WHITE);
            scraperWebView.draw(c);

            // Check that the rendered WebView is not blank white
            int nonWhite = 0;
            int stepX = Math.max(1, w / 24);
            int stepY = Math.max(1, h / 24);
            for (int y = h / 6; y < h * 5 / 6; y += stepY) {
                for (int x = w / 6; x < w * 5 / 6; x += stepX) {
                    int px = full.getPixel(x, y);
                    int r = Color.red(px), g = Color.green(px), b = Color.blue(px);
                    if (r < 240 || g < 240 || b < 240) {
                        nonWhite++;
                    }
                }
            }
            if (nonWhite < 8) {
                full.recycle();
                return "";
            }

            // Downscale to <= 920px wide for compact encrypted vault storage
            android.graphics.Bitmap outBmp = full;
            if (w > 920) {
                int newH = Math.max(1, Math.round(h * (920f / w)));
                outBmp = android.graphics.Bitmap.createScaledBitmap(full, 920, newH, true);
                full.recycle();
            }
            ByteArrayOutputStream baos = new ByteArrayOutputStream();
            outBmp.compress(android.graphics.Bitmap.CompressFormat.JPEG, 76, baos);
            outBmp.recycle();
            String b64 = android.util.Base64.encodeToString(baos.toByteArray(), android.util.Base64.NO_WRAP);
            return b64.isEmpty() ? "" : ("data:image/jpeg;base64," + b64);
        } catch (Exception ignored) {
            return "";
        }
    }

    private void pollDayforceSummaryReadyAndIngest(
            final JSONArray statements,
            final int idx,
            final int maxDetails,
            final int detailsFetched,
            final int snapshotsCaptured,
            final String stmtId,
            final String payDate,
            final String checkType,
            final String finalImg,
            final int summaryPass,
            final int generation
    ) {
        mainHandler.postDelayed(() -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String grabSummaryJs = "(function(){" +
                    "var p = document.querySelector('#SlideOutPanel_2, .slideOutPanel');" +
                    "var hasTbl = !!(p && p.querySelector('table.breakdown'));" +
                    "if (!hasTbl && " + (summaryPass < 6 ? "true" : "false") + ") return 'WAIT';" +
                    "return p ? p.outerHTML : (document.documentElement ? document.documentElement.outerHTML : '');" +
                    "})();";
            scraperWebView.evaluateJavascript(grabSummaryJs, htmlJson -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                String rawHtml = unquoteJsString(htmlJson);
                if ("WAIT".equals(rawHtml)) {
                    pollDayforceSummaryReadyAndIngest(statements, idx, maxDetails, detailsFetched, snapshotsCaptured, stmtId, payDate, checkType, finalImg, summaryPass + 1, generation);
                    return;
                }
                boolean savedToFile = false;
                if (finalImg != null && finalImg.startsWith("data:image/") && stmtId != null && !stmtId.isEmpty()) {
                    savedToFile = PortalHelper.savePaycheckSnapshot(MainActivity.this, stmtId, finalImg);
                }
                pendingDayforceSnapshot = savedToFile ? "" : (finalImg != null ? finalImg : "");
                String snapFlag = savedToFile ? "NATIVE_FILE" : "";
                String bridgeJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.ingestPaycheckDetailHtml) ? window.TimecardBridge.ingestPaycheckDetailHtml("
                        + quoteForJs(rawHtml) + "," + quoteForJs(stmtId) + "," + quoteForJs(payDate) + "," + quoteForJs(checkType) + "," + quoteForJs(snapFlag) + "," + quoteForJs(lastSnapDiag)
                        + ") : 'ERR';}catch(e){return 'ERR';}})()";
                dashboardWebView.evaluateJavascript(bridgeJs, ingRes -> {
                    if (!isSyncRunning || generation != syncGeneration) return;
                    boolean ok = ingRes != null && ingRes.contains("OK");
                    fetchDayforceStatementDetail(statements, idx + 1, maxDetails, detailsFetched + (ok ? 1 : 0), snapshotsCaptured, generation);
                });
            });
        }, summaryPass == 0 ? 220 : 180);
    }

    private void pollForLegacyPaychecksList(final int attempt, final int generation) {
        if (!isSyncRunning || generation != syncGeneration) return;
        if (attempt > 45) {
            if (chainedFullSyncDoneMsg != null) {
                String fallback = chainedFullSyncDoneMsg;
                int cnt = chainedFullSyncCount;
                chainedFullSyncDoneMsg = null;
                chainedFullSyncCount = 0;
                sendFinishToDashboard(true, fallback, cnt, false);
                return;
            }
            sendFinishToDashboard(
                    false,
                    "Timed out loading Legacy Paycheck Archive. Please make sure you are signed in and try again.",
                    0,
                    !checkCookiesLoggedIn()
            );
            return;
        }

        if (scraperWebView != null) {
            PortalHelper.injectMicrosoftSecurityBypass(this, scraperWebView);
        }

        String probeJs = "(function(){" +
                "try {" +
                "  var href = (window.location.href || '').toLowerCase();" +
                "  if (href.indexOf('login.microsoftonline.com') !== -1 || document.querySelector('input[name=\"loginfmt\"], input[type=\"password\"]')) {" +
                "    return JSON.stringify({status:'LOGIN'});" +
                "  }" +
                "  var rows = document.querySelectorAll('#tableBodyData tr.checkPayNumberRow');" +
                "  if (!rows || rows.length === 0) return JSON.stringify({status:'WAIT', href: href});" +
                "  var dtos = [];" +
                "  for (var i = 0; i < rows.length; i++) {" +
                "    var inp = rows[i].querySelector('input[type=\"hidden\"]');" +
                "    var val = inp ? (inp.value || '').trim() : '';" +
                "    if (!val) continue;" +
                "    var parts = val.split(',');" +
                "    if (parts.length >= 3) {" +
                "      dtos.push({CheckNumber: parts[0].trim(), CheckDt: parts[1].trim(), PayEndDt: parts[2].trim()});" +
                "    }" +
                "  }" +
                "  if (dtos.length === 0) return JSON.stringify({status:'WAIT', href: href});" +
                "  return JSON.stringify({status:'READY', dtos: dtos});" +
                "} catch(e) { return JSON.stringify({status:'ERR', msg: String(e)}); }" +
                "})();";

        scraperWebView.evaluateJavascript(probeJs, res -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            String decoded = unquoteJsString(res);
            try {
                JSONObject obj = new JSONObject(decoded);
                String status = obj.optString("status", "WAIT");
                if ("LOGIN".equals(status) && attempt >= 8) {
                    if (chainedFullSyncDoneMsg != null) {
                        String fallback = chainedFullSyncDoneMsg;
                        int cnt = chainedFullSyncCount;
                        chainedFullSyncDoneMsg = null;
                        chainedFullSyncCount = 0;
                        sendFinishToDashboard(true, fallback, cnt, false);
                        return;
                    }
                    sendFinishToDashboard(
                            false,
                            "Session expired. Please tap Log In first before syncing legacy paychecks.",
                            0,
                            true
                    );
                    return;
                }
                if ("READY".equals(status)) {
                    final JSONArray allDtos = obj.optJSONArray("dtos");
                    final int totalFound = allDtos != null ? allDtos.length() : 0;
                    if (totalFound == 0) {
                        markLegacyPaychecksSynced();
                        String msg = chainedFullSyncDoneMsg != null
                                ? chainedFullSyncDoneMsg
                                : "No legacy paychecks found on the portal.";
                        int cnt = chainedFullSyncDoneMsg != null ? chainedFullSyncCount : 0;
                        chainedFullSyncDoneMsg = null;
                        chainedFullSyncCount = 0;
                        sendFinishToDashboard(true, msg, cnt, false);
                        return;
                    }
                    sendProgressToDashboard(95, "Legacy Archive Loaded", "Found " + totalFound + " historical paychecks. Checking missing records...", false);
                    String filterJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.filterMissingLegacyPaycheckDtosJson) ? window.TimecardBridge.filterMissingLegacyPaycheckDtosJson("
                            + quoteForJs(allDtos.toString()) + ") : '[]';}catch(e){return '[]';}})()";
                    dashboardWebView.evaluateJavascript(filterJs, filteredRes -> {
                        if (!isSyncRunning || generation != syncGeneration) return;
                        String filteredJson = unquoteJsString(filteredRes);
                        JSONArray missingDtos;
                        try {
                            missingDtos = new JSONArray(filteredJson);
                        } catch (Exception e) {
                            missingDtos = allDtos;
                        }
                        if (missingDtos.length() == 0) {
                            markLegacyPaychecksSynced();
                            CookieManager.getInstance().flush();
                            String msg = chainedFullSyncDoneMsg != null
                                    ? chainedFullSyncDoneMsg
                                    : "All " + totalFound + " legacy paychecks are already saved in Archive!";
                            int cnt = chainedFullSyncDoneMsg != null ? Math.max(chainedFullSyncCount, totalFound) : totalFound;
                            chainedFullSyncDoneMsg = null;
                            chainedFullSyncCount = 0;
                            sendFinishToDashboard(true, msg, cnt, false);
                            return;
                        }
                        fetchLegacyPaycheckBatch(missingDtos, 0, 0, totalFound, generation);
                    });
                    return;
                }
            } catch (Exception ignored) {}

            int pct = Math.min(20, 12 + (attempt / 3));
            sendProgressToDashboard(pct, "Connecting to Legacy Archive", "Loading historical paychecks list...", false);
            mainHandler.postDelayed(() -> pollForLegacyPaychecksList(attempt + 1, generation), 800);
        });
    }

    private void fetchLegacyPaycheckBatch(
            final JSONArray missingDtos,
            final int startIdx,
            final int syncedSoFar,
            final int totalFound,
            final int generation
    ) {
        if (!isSyncRunning || generation != syncGeneration) return;
        final int totalMissing = missingDtos.length();
        if (startIdx >= totalMissing) {
            markLegacyPaychecksSynced();
            CookieManager.getInstance().flush();
            String finalMsg = chainedFullSyncDoneMsg != null
                    ? "Synced " + weeksSyncedCount + " week(s), Time Off, Dayforce & " + syncedSoFar + " legacy paychecks!"
                    : "Synced " + syncedSoFar + " legacy paycheck(s) into Archive (" + totalFound + " total available)!";
            int finalCount = chainedFullSyncDoneMsg != null ? Math.max(chainedFullSyncCount, syncedSoFar) : syncedSoFar;
            chainedFullSyncDoneMsg = null;
            chainedFullSyncCount = 0;
            sendFinishToDashboard(true, finalMsg, finalCount, false);
            return;
        }

        final int batchSize = 25;
        final int endIdx = Math.min(startIdx + batchSize, totalMissing);
        JSONArray batch = new JSONArray();
        for (int i = startIdx; i < endIdx; i++) {
            JSONObject item = missingDtos.optJSONObject(i);
            if (item != null) batch.put(item);
        }

        int pct = Math.min(95, 25 + (int) (((float) endIdx / Math.max(1, totalMissing)) * 68));
        sendProgressToDashboard(
                pct,
                "Syncing Legacy Paychecks",
                "Fetching paychecks " + (startIdx + 1) + "-" + endIdx + " of " + totalMissing + "...",
                false
        );

        String startBatchJs = "(function(dtosJson){" +
                "window.__tvcLegacyBatch = {done:false, ok:false, html:'', err:''};" +
                "try {" +
                "  var dtos = JSON.parse(dtosJson);" +
                "  fetch('/ViewPayCheckDetails/LoadPage', {" +
                "    method: 'POST'," +
                "    credentials: 'same-origin'," +
                "    headers: {'Content-Type': 'application/json; charset=utf-8', 'X-Requested-With': 'XMLHttpRequest'}," +
                "    body: JSON.stringify({checkDetailsItemDtos: dtos, sDate: '', tDate: ''})" +
                "  }).then(function(r){ return r.json(); }).then(function(data){" +
                "    if (!data || !data.redirectTo) { window.__tvcLegacyBatch = {done:true, ok:false, html:'', err:'No redirectTo'}; return; }" +
                "    return fetch(data.redirectTo, {method:'GET', credentials:'same-origin'}).then(function(r2){ return r2.text(); }).then(function(html){" +
                "      window.__tvcLegacyBatch = {done:true, ok:true, html: html || '', err:''};" +
                "    });" +
                "  }).catch(function(err){ window.__tvcLegacyBatch = {done:true, ok:false, html:'', err: String(err)}; });" +
                "} catch(e) { window.__tvcLegacyBatch = {done:true, ok:false, html:'', err: String(e)}; }" +
                "return 'STARTED';" +
                "})(" + quoteForJs(batch.toString()) + ");";

        scraperWebView.evaluateJavascript(startBatchJs, ignored -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            pollLegacyBatchResult(missingDtos, endIdx, syncedSoFar, totalFound, 0, generation);
        });
    }

    private void pollLegacyBatchResult(
            final JSONArray missingDtos,
            final int nextIdx,
            final int syncedSoFar,
            final int totalFound,
            final int pollCount,
            final int generation
    ) {
        mainHandler.postDelayed(() -> {
            if (!isSyncRunning || generation != syncGeneration) return;
            if (pollCount > 60) {
                // Skip stalled batch and continue with remaining batches
                fetchLegacyPaycheckBatch(missingDtos, nextIdx, syncedSoFar, totalFound, generation);
                return;
            }
            String checkJs = "(function(){" +
                    "var st = window.__tvcLegacyBatch;" +
                    "if (!st || !st.done) return JSON.stringify({done:false});" +
                    "var out = JSON.stringify({done:true, ok:!!st.ok, html: st.html || ''});" +
                    "window.__tvcLegacyBatch = null;" +
                    "return out;" +
                    "})();";
            scraperWebView.evaluateJavascript(checkJs, res -> {
                if (!isSyncRunning || generation != syncGeneration) return;
                String decoded = unquoteJsString(res);
                try {
                    JSONObject obj = new JSONObject(decoded);
                    if (!obj.optBoolean("done", false)) {
                        pollLegacyBatchResult(missingDtos, nextIdx, syncedSoFar, totalFound, pollCount + 1, generation);
                        return;
                    }
                    String html = obj.optString("html", "");
                    if (obj.optBoolean("ok", false) && !html.isEmpty()) {
                        String ingestJs = "(function(){try{return (window.TimecardBridge && window.TimecardBridge.ingestLegacyPaycheckDetailsHtml) ? window.TimecardBridge.ingestLegacyPaycheckDetailsHtml("
                                + quoteForJs(html) + ") : '{\"ok\":false,\"count\":0}';}catch(e){return '{\"ok\":false,\"count\":0}';}})()";
                        dashboardWebView.evaluateJavascript(ingestJs, ingRes -> {
                            if (!isSyncRunning || generation != syncGeneration) return;
                            int added = 0;
                            try {
                                JSONObject rObj = new JSONObject(unquoteJsString(ingRes));
                                added = rObj.optInt("count", 0);
                            } catch (Exception ignored) {}
                            fetchLegacyPaycheckBatch(missingDtos, nextIdx, syncedSoFar + added, totalFound, generation);
                        });
                    } else {
                        fetchLegacyPaycheckBatch(missingDtos, nextIdx, syncedSoFar, totalFound, generation);
                    }
                } catch (Exception e) {
                    pollLegacyBatchResult(missingDtos, nextIdx, syncedSoFar, totalFound, pollCount + 1, generation);
                }
            });
        }, pollCount == 0 ? 350 : 250);
    }

    private String unquoteJsString(String raw) {
        return PortalHelper.unquoteJsString(raw);
    }

    private void downloadAndInstallApk(final String customApkUrl) {
        if (isApkDownloading) {
            Toast.makeText(this, "APK download already in progress...", Toast.LENGTH_SHORT).show();
            return;
        }
        String sanitizedCustomUrl = (customApkUrl != null && PortalHelper.isAllowedOtaUrl(customApkUrl))
                ? customApkUrl.trim()
                : null;

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            if (!getPackageManager().canRequestPackageInstalls()) {
                pendingApkInstallAfterPermission = true;
                pendingApkUrl = sanitizedCustomUrl;
                Toast.makeText(this, "Enable 'Allow from this source' and press Back to install", Toast.LENGTH_LONG).show();
                try {
                    Intent permIntent = new Intent(
                            android.provider.Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                            Uri.parse("package:" + getPackageName())
                    );
                    startActivity(permIntent);
                    return;
                } catch (Exception ignored) {}
            }
        }

        isApkDownloading = true;
        if (dashboardWebView != null) {
            dashboardWebView.evaluateJavascript(
                    "if(window.TimecardBridge && window.TimecardBridge.onApkDownloadStatus){window.TimecardBridge.onApkDownloadStatus({downloading:true,message:'Downloading & verifying Timecard-Tracker.apk...'});}",
                    null
            );
        }

        bgExecutor.execute(() -> {
            File apkFile = ApkFileProvider.getApkUpdateFile(MainActivity.this);
            try {
                String repo = getActiveGitHubRepo();
                long ts = System.currentTimeMillis();

                // Resolve expected apk_sha256 from live version.json first, falling back to stored ota_version.json
                String expectedApkSha256 = "";
                String remoteApkUrl = "";
                String[] versionUrls = uniqueNonEmptyUrls(
                        "https://github.com/" + repo + "/releases/latest/download/version.json?t=" + ts,
                        "https://raw.githubusercontent.com/" + repo + "/main/version.json?t=" + ts,
                        "https://cdn.jsdelivr.net/gh/" + repo + "@main/version.json?t=" + ts
                );
                String liveVersionJson = fetchJsonWithFailover(versionUrls, 3500);
                if (liveVersionJson != null) {
                    try {
                        JSONObject remoteMeta = new JSONObject(liveVersionJson);
                        expectedApkSha256 = remoteMeta.optString("apk_sha256", "").trim().toLowerCase(Locale.ROOT);
                        remoteApkUrl = remoteMeta.optString("apk_url", "").trim();
                    } catch (Exception ignored) {}
                }
                if (expectedApkSha256.isEmpty()) {
                    expectedApkSha256 = getCurrentOtaInfo().optString("apk_sha256", "").trim().toLowerCase(Locale.ROOT);
                }

                String defaultReleaseApkUrl = "https://github.com/" + repo + "/releases/latest/download/Timecard-Tracker.apk";
                String primaryUrl = sanitizedCustomUrl != null
                        ? sanitizedCustomUrl
                        : (PortalHelper.isAllowedOtaUrl(remoteApkUrl)
                            ? remoteApkUrl
                            : defaultReleaseApkUrl);
                String primaryCacheBusted = primaryUrl + (primaryUrl.contains("?") ? "&t=" : "?t=") + ts;
                String[] candidateApkUrls = uniqueNonEmptyUrls(
                        "https://github.com/" + repo + "/releases/latest/download/Timecard-Tracker.apk?t=" + ts,
                        primaryCacheBusted,
                        "https://raw.githubusercontent.com/" + repo + "/main/Timecard-Tracker.apk?t=" + ts,
                        "https://cdn.jsdelivr.net/gh/" + repo + "@main/Timecard-Tracker.apk?t=" + ts
                );

                boolean ok = downloadBundleWithFailover(candidateApkUrls, apkFile, 12000, expectedApkSha256);
                boolean validApk = false;
                if (ok && apkFile.exists() && apkFile.length() > 50000) {
                    try (FileInputStream fis = new FileInputStream(apkFile)) {
                        int b0 = fis.read();
                        int b1 = fis.read();
                        validApk = (b0 == 'P' && b1 == 'K');
                    } catch (Exception ignored) {}
                }

                // Mandatory SHA-256 verification on Timecard-Tracker-update.apk before launching PackageInstaller
                boolean shaVerified = validApk && verifyFileSha256(apkFile, expectedApkSha256);
                if (!validApk || !shaVerified) {
                    if (apkFile.exists()) apkFile.delete();
                    isApkDownloading = false;
                    final String errMsg = (validApk && !shaVerified)
                            ? "APK SHA-256 verification failed. Deleted tampered/corrupted file."
                            : "Could not download verified APK from GitHub.";
                    mainHandler.post(() -> {
                        Toast.makeText(MainActivity.this, errMsg, Toast.LENGTH_LONG).show();
                        if (dashboardWebView != null) {
                            String js = String.format(
                                    "if(window.TimecardBridge && window.TimecardBridge.onApkDownloadStatus){window.TimecardBridge.onApkDownloadStatus({error:true,message:%s});}",
                                    JSONObject.quote(errMsg)
                            );
                            dashboardWebView.evaluateJavascript(js, null);
                        }
                    });
                    return;
                }

                isApkDownloading = false;
                mainHandler.post(() -> {
                    if (dashboardWebView != null) {
                        dashboardWebView.evaluateJavascript(
                                "if(window.TimecardBridge && window.TimecardBridge.onApkDownloadStatus){window.TimecardBridge.onApkDownloadStatus({installing:true,message:'SHA-256 verified! Launching Android installer...'});}",
                                null
                        );
                    }
                    try {
                        Uri apkUri = ApkFileProvider.getApkContentUri();
                        Intent installIntent = new Intent(Intent.ACTION_VIEW);
                        installIntent.setDataAndType(apkUri, "application/vnd.android.package-archive");
                        installIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                        startActivity(installIntent);
                    } catch (Exception e) {
                        Toast.makeText(MainActivity.this, "Installer error: " + e.getMessage(), Toast.LENGTH_LONG).show();
                    }
                });
            } catch (Exception e) {
                if (apkFile.exists()) apkFile.delete();
                isApkDownloading = false;
                mainHandler.post(() -> Toast.makeText(MainActivity.this, "APK update failed: " + e.getMessage(), Toast.LENGTH_LONG).show());
            }
        });
    }

    private long lastAutoOtaCheckMs = 0L;

    @Override
    protected void onResume() {
        super.onResume();
        TimecardSyncJobService.schedule(this);
        long nowMs = System.currentTimeMillis();
        if (nowMs - lastAutoOtaCheckMs >= 15L * 60L * 1000L) {
            lastAutoOtaCheckMs = nowMs;
            mainHandler.postDelayed(() -> performOtaCheckAndDownload(false), 1800);
        }
        if (pendingApkInstallAfterPermission) {
            pendingApkInstallAfterPermission = false;
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O || getPackageManager().canRequestPackageInstalls()) {
                final String urlToInstall = pendingApkUrl;
                pendingApkUrl = null;
                mainHandler.postDelayed(() -> downloadAndInstallApk(urlToInstall), 350);
            }
        }
        if (dashboardWebView != null) {
            handleNotificationIntent(getIntent());
            dashboardWebView.evaluateJavascript(
                    "if(window.onAppResumedSmartCheck){window.onAppResumedSmartCheck();}",
                    null
            );
        }
    }

    @Override
    protected void onDestroy() {
        if (Build.VERSION.SDK_INT >= 33 && predictiveBackCallback != null) {
            try {
                getOnBackInvokedDispatcher().unregisterOnBackInvokedCallback(predictiveBackCallback);
            } catch (Exception ignored) {}
            predictiveBackCallback = null;
        }
        cancelSyncWatchdog();
        mainHandler.removeCallbacksAndMessages(null);
        bgExecutor.shutdownNow();
        try {
            if (scraperWebView != null) {
                scraperWebView.stopLoading();
                scraperWebView.destroy();
                scraperWebView = null;
            }
            if (dashboardWebView != null) {
                dashboardWebView.stopLoading();
                dashboardWebView.destroy();
                dashboardWebView = null;
            }
        } catch (Exception ignored) {}
        super.onDestroy();
    }

    private boolean handleBackNavigation() {
        if (isInteractiveLoginMode && loginOverlayContainer != null && loginOverlayContainer.getVisibility() == View.VISIBLE) {
            isInteractiveLoginMode = false;
            if (scraperWebView != null) scraperWebView.setAlpha(1f);
            loginOverlayContainer.setVisibility(View.GONE);
            if (!checkCookiesLoggedIn()) {
                sendFinishToDashboard(false, "Sign-in cancelled. Tap Log In when ready.", weeksSyncedCount, true);
            }
            return true;
        }
        return false;
    }

    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        if (handleBackNavigation()) {
            return;
        }
        super.onBackPressed();
    }

    public class AndroidNativeBridge {

        @JavascriptInterface
        public String consumePendingSnapshot() {
            String s = pendingDayforceSnapshot;
            pendingDayforceSnapshot = "";
            return s != null ? s : "";
        }

        @JavascriptInterface
        public boolean savePaycheckSnapshot(String stmtId, String dataUrl) {
            return PortalHelper.savePaycheckSnapshot(MainActivity.this, stmtId, dataUrl);
        }

        @JavascriptInterface
        public String loadPaycheckSnapshot(String stmtId) {
            return PortalHelper.loadPaycheckSnapshot(MainActivity.this, stmtId);
        }

        @JavascriptInterface
        public boolean hasPaycheckSnapshot(String stmtId) {
            return PortalHelper.hasPaycheckSnapshot(MainActivity.this, stmtId);
        }

        @JavascriptInterface
        public String loadStateJson() {
            return PortalHelper.readFileString(MainActivity.this, STORE_FILENAME);
        }

        @JavascriptInterface
        public void saveStateJson(String json) {
            PortalHelper.writeTextFileAtomic(MainActivity.this, STORE_FILENAME, json);
        }

        @JavascriptInterface
        public long getStoreLastModified() {
            return PortalHelper.getStoreLastModified(MainActivity.this);
        }

        @JavascriptInterface
        public boolean isIgnoringBatteryOptimizations() {
            return PortalHelper.isIgnoringBatteryOptimizations(MainActivity.this);
        }

        @JavascriptInterface
        public void requestIgnoreBatteryOptimizations() {
            mainHandler.post(() -> PortalHelper.requestIgnoreBatteryOptimizations(MainActivity.this));
        }

        @JavascriptInterface
        public void saveArchiveJson(final String jsonInput) {
            if (jsonInput == null || jsonInput.trim().isEmpty()) return;
            bgExecutor.execute(() -> PortalHelper.mergeAndSaveArchiveJsonSync(MainActivity.this, jsonInput));
        }

        @JavascriptInterface
        public String loadArchiveJson() {
            return PortalHelper.readFileString(MainActivity.this, ARCHIVE_FILENAME);
        }

        @JavascriptInterface
        public void startBackgroundSync() {
            startBackgroundSyncWithOptions(0, true);
        }

        @JavascriptInterface
        public boolean isLoggedIn() {
            return checkCookiesLoggedIn();
        }

        @JavascriptInterface
        public void showTimecardNotificationForShift(String title, String message, String weekEndDate, String shiftDate) {
            mainHandler.post(() -> postNativeNotification(title, message, weekEndDate, shiftDate));
        }

        @JavascriptInterface
        public void logoutSession() {
            syncGeneration++;
            isSyncRunning = false;
            isInteractiveLoginMode = false;
            wrapperLoadedPolls = 0;
            cancelSyncWatchdog();
            setAuthenticatedFlag(false);
            PortalHelper.clearBackgroundSyncPrefs(MainActivity.this);
            try {
                File f = new File(getFilesDir(), STORE_FILENAME);
                if (f.exists()) {
                    f.delete();
                }
                // NOTE: ARCHIVE_FILENAME is a permanent vault and is NEVER deleted on logout!
            } catch (Exception ignored) {}
            mainHandler.post(() -> {
                CookieManager cm = CookieManager.getInstance();
                cm.removeAllCookies(null);
                cm.flush();
                if (scraperWebView != null) {
                    scraperWebView.stopLoading();
                    scraperWebView.clearCache(true);
                    scraperWebView.clearHistory();
                    scraperWebView.setAlpha(1f);
                    scraperWebView.loadUrl("about:blank");
                }
                if (loginOverlayContainer != null) {
                    loginOverlayContainer.setVisibility(View.GONE);
                }
            });
        }

        @JavascriptInterface
        public void openLoginSheet() {
            mainHandler.post(() -> {
                TimecardSyncJobService.schedule(MainActivity.this);
                // On first login, automatically sync all 8+ weeks as soon as login completes.
                // Keep loginOverlayContainer hidden until scraperWebView lands on a sign-in/SSO page
                // so the portal's own timecard background never flashes.
                final int gen = ++syncGeneration;
                isSyncRunning = true;
                isInteractiveLoginMode = true;
                requestedMaxWeeks = 0;
                requestedSyncTimeoff = true;
                weeksSyncedCount = 0;
        weeksFailedCount = 0;
                wrapperLoadedPolls = 0;
                armSyncWatchdog(gen, 210_000L);
                if (scraperWebView != null) {
                    scraperWebView.onResume();
                    scraperWebView.stopLoading();
                    scraperWebView.setAlpha(1f);
                }
                hidePortalOverlayImmediately(scraperWebView);
                sendProgressToDashboard(12, "Connecting to Sign-In", "Opening secure SSO sign-in...", false);
                scraperWebView.loadUrl(getTimecardPortalUrl());
                mainHandler.postDelayed(() -> pollForTimecardWrapper(0, gen), 400);
            });
        }

        @JavascriptInterface
        public void startBackgroundSyncWithOptions(int maxWeeks, boolean syncTimeoff) {
            mainHandler.post(() -> {
                final int gen = ++syncGeneration;
                isSyncRunning = true;
                isInteractiveLoginMode = false;
                requestedMaxWeeks = maxWeeks;
                requestedSyncTimeoff = syncTimeoff;
                weeksSyncedCount = 0;
        weeksFailedCount = 0;
                wrapperLoadedPolls = 0;
                armSyncWatchdog(gen, maxWeeks == 1 ? 45_000L : 150_000L);
                if (scraperWebView != null) {
                    scraperWebView.onResume();
                    scraperWebView.stopLoading();
                    PortalHelper.setupWebViewDefaults(scraperWebView);
                    scraperWebView.setAlpha(1f);
                }
                // Keep scraperWebView laid out behind opaque dashboardWebView so Chromium never throttles background sync
                hideOverlayKeepLayoutBehindDashboard();
                String msg = (maxWeeks == 1)
                        ? "Refreshing current pending week in background..."
                        : "Navigating to Time Card Viewer in background...";
                sendProgressToDashboard(15, maxWeeks == 1 ? "Refreshing Current Week" : "Connecting", msg, false);
                scraperWebView.loadUrl("about:blank");
                mainHandler.postDelayed(() -> {
                    if (!isSyncRunning || gen != syncGeneration) return;
                    hideOverlayKeepLayoutBehindDashboard();
                    scraperWebView.loadUrl(getTimecardPortalUrl());
                    mainHandler.postDelayed(() -> pollForTimecardWrapper(0, gen), 900);
                }, 120);
            });
        }

        @JavascriptInterface
        public void checkForUpdates(boolean manual) {
            mainHandler.post(() -> performOtaCheckAndDownload(manual));
        }

        @JavascriptInterface
        public void reloadApp() {
            mainHandler.post(() -> {
                if (dashboardWebView != null) {
                    dashboardWebView.clearCache(true);
                    dashboardWebView.reload();
                }
            });
        }

        @JavascriptInterface
        public String getOtaStatusJson() {
            return getCurrentOtaInfo().toString();
        }

        @JavascriptInterface
        public long getApkBuild() {
            return APP_BASE_BUILD;
        }

        @JavascriptInterface
        public void downloadAndInstallApk(String ignoredCustomUrl) {
            // Always resolve APK URL from the verified pinned GitHub Releases manifest, never from JS arguments
            mainHandler.post(() -> MainActivity.this.downloadAndInstallApk(null));
        }

        @JavascriptInterface
        public void resetOtaToFactory() {
            mainHandler.post(() -> {
                File otaDir = new File(getFilesDir(), OTA_DIR_NAME);
                deleteDirRecursively(otaDir);
                new File(getFilesDir(), OTA_VERSION_FILENAME).delete();
                Toast.makeText(MainActivity.this, "Reverted to factory APK assets", Toast.LENGTH_SHORT).show();
                if (dashboardWebView != null) {
                    dashboardWebView.clearCache(true);
                    dashboardWebView.reload();
                }
            });
        }

        @JavascriptInterface
        public String getCloudSyncConfigJson() {
            return PortalHelper.getCloudSyncConfigPublicJson(MainActivity.this);
        }

        @JavascriptInterface
        public String saveCloudSyncConfig(String url, String token, String passphrase) {
            return PortalHelper.saveCloudSyncConfig(MainActivity.this, url, token, passphrase);
        }

        @JavascriptInterface
        public void runCloudVaultSyncNow() {
            bgExecutor.execute(() -> {
                String resJson = PortalHelper.syncWithCloudVault(MainActivity.this);
                mainHandler.post(() -> {
                    if (dashboardWebView != null) {
                        dashboardWebView.evaluateJavascript(
                                "if(window.onCloudSyncResult){window.onCloudSyncResult(" + resJson + ");}",
                                null
                        );
                    }
                });
            });
        }
    }
}


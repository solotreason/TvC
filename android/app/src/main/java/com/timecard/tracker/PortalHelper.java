package com.timecard.tracker;

import android.annotation.SuppressLint;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Build;
import android.os.PowerManager;
import android.provider.Settings;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.webkit.CookieManager;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Set;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.PBEKeySpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * Shared portal URL resolution, synchronized atomic disk storage, WebView asset/auth helpers,
 * and native shift notifications shared cleanly across MainActivity and TimecardSyncJobService.
 */
final class PortalHelper {

    static final String APP_HOST = "appassets.local";
    static final String NOTIFICATION_CHANNEL_ID = "daily_timecard_channel";
    static final String STORE_FILENAME = "timecard_store_v4.json";
    static final String ARCHIVE_FILENAME = "timecard_archive_v1.json";
    static final String AUTH_MARKER_FILENAME = "portal_auth_v4.flag";
    static final String PORTAL_CFG_FILENAME = "portal_config.json";
    static final String CLOUD_CFG_FILENAME = "cloud_sync_cfg.json";
    static final String OTA_DIR_NAME = "ota_bundle";
    static final String PREFS_NAME = "tvc_prefs";
    static final String PREF_LAST_BG_SYNC_MS = "last_bg_sync_ms";
    static final String PREF_LAST_PAGE_FINGERPRINT = "last_page_fingerprint_v1";
    static final String PREF_LAST_TIMEOFF_SYNC_MS = "last_timeoff_bg_sync_ms";
    static final String PREF_LAST_TIMEOFF_FINGERPRINT = "last_timeoff_fingerprint_v1";
    static final String PREF_LAST_ROLLOVER_SYNC_MS = "last_rollover_bg_sync_ms";
    static final String PREF_BG_CONSECUTIVE_FAILURES = "bg_consecutive_failures_v1";
    static final String PREF_BG_COOLDOWN_UNTIL_MS = "bg_cooldown_until_ms_v1";
    static final String PREF_AUTH_SESSION_EXPIRED = "auth_session_expired_v1";
    static final String PREF_SESSION_EXPIRED_NOTIFIED = "session_expired_notified_v1";
    static final String PREF_SESSION_EXPIRED_STREAK = "session_expired_streak_v1";
    static final String PREF_FG_SYNC_ACTIVE_UNTIL_MS = "fg_sync_active_until_ms_v1";

    static void setForegroundSyncActive(Context context, boolean active) {
        try {
            long untilMs = active ? (System.currentTimeMillis() + 3L * 60L * 1000L) : 0L;
            context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    .edit()
                    .putLong(PREF_FG_SYNC_ACTIVE_UNTIL_MS, untilMs)
                    .apply();
        } catch (Exception ignored) {}
    }

    static boolean isForegroundSyncActive(Context context) {
        try {
            long untilMs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    .getLong(PREF_FG_SYNC_ACTIVE_UNTIL_MS, 0L);
            return untilMs > System.currentTimeMillis();
        } catch (Exception ignored) {
            return false;
        }
    }
    static final String PREF_NOTIFIED_SIGNATURES = "notified_shift_signatures_v2";
    static final String PREF_LAST_NOTIF_KEY = "last_notif_dedup_key_v1";
    static final String PREF_LAST_NOTIF_BODY_HASH = "last_notif_body_hash_v1";
    static final String PREF_LAST_NOTIF_MS = "last_notif_dedup_ms_v1";
    static final int MAX_NOTIFIED_SIGNATURES = 400;
    private static final long CROSS_CALLER_NOTIF_DEDUP_MS = 90_000L;
    private static final long IDENTICAL_PAYLOAD_DEDUP_MS = 10 * 60 * 1000L;

    static final String EXTRA_WEEK_END_DATE = "EXTRA_WEEK_END_DATE";
    static final String EXTRA_SHIFT_DATE = "EXTRA_SHIFT_DATE";

    static final String DEFAULT_TIMECARD_PATH = "/us/en/tools-and-resources/pay-and-benefits/time-card-viewer.html";
    static final String DEFAULT_TIMEOFF_PATH = "/us/en/tools-and-resources/pay-and-benefits/time-off-viewer.html";
    static final String DAYFORCE_EARNINGS_HASH = "#RW1wbG95ZWVFYXJuaW5nPyZPbk5hdmlnYXRlPUNyZWF0ZU5ld1JlcXVlc3Q%3D";

    private static final String DEFAULT_PORTAL_BASE_B64 = "aHR0cHM6Ly93d3cudXBzZXJzLmNvbQ==";
    private static final String DEFAULT_PAYCHECK_PATH_B64 =
            "L3VzL2VuL3Rvb2xzLWFuZC1yZXNvdXJjZXMvYXBwbGljYXRpb25zL3ZpZXctcGF5Y2hlY2stZGF5Zm9yY2UuaHRtbA==";
    private static final String LEGACY_PAYCHECK_URL_B64 = "aHR0cHM6Ly92cGF5Y2hrLnVwcy5jb20v";
    private static final String USER_AGENT_MOBILE =
            "Mozilla/5.0 (Linux; Android 14; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36";

    private static final Object FILE_LOCK = new Object();
    private static final Object NOTIF_LOCK = new Object();
    private static final String KEYSTORE_PROVIDER = "AndroidKeyStore";
    private static final String VAULT_KEY_ALIAS = "tvc_vault_aes256_gcm_v1";
    private static final String ENC_PREFIX = "TVC_ENC_V1:";
    private static final int GCM_IV_BYTES = 12;
    private static final int GCM_TAG_BITS = 128;

    private static final String SNAPSHOT_PREFIX = "snap_";
    private static final String SNAPSHOT_SUFFIX = ".enc";

    private PortalHelper() {}

    private static boolean isSensitiveEncryptedFile(String filename) {
        if (filename == null) return false;
        return STORE_FILENAME.equals(filename)
                || ARCHIVE_FILENAME.equals(filename)
                || CLOUD_CFG_FILENAME.equals(filename)
                || (filename.startsWith(SNAPSHOT_PREFIX) && filename.endsWith(SNAPSHOT_SUFFIX));
    }

    private static String sanitizeSnapshotFilename(String stmtId) {
        if (stmtId == null) return null;
        String cleaned = stmtId.trim().replaceAll("[^A-Za-z0-9_-]", "");
        if (cleaned.isEmpty() || cleaned.length() > 64) return null;
        return SNAPSHOT_PREFIX + cleaned + SNAPSHOT_SUFFIX;
    }

    /** Saves a single paycheck PDF snapshot JPEG data URL into its own AES-256-GCM encrypted file. */
    static boolean savePaycheckSnapshot(Context context, String stmtId, String dataUrl) {
        if (context == null || dataUrl == null || !dataUrl.startsWith("data:image/")) return false;
        String fname = sanitizeSnapshotFilename(stmtId);
        if (fname == null) return false;
        writeTextFileAtomic(context, fname, dataUrl);
        File target = new File(context.getFilesDir(), fname);
        return target.exists() && target.length() > 32;
    }

    /** Loads and decrypts a single paycheck PDF snapshot JPEG data URL on-demand. */
    static String loadPaycheckSnapshot(Context context, String stmtId) {
        if (context == null) return "";
        String fname = sanitizeSnapshotFilename(stmtId);
        if (fname == null) return "";
        return readFileString(context, fname);
    }

    /** Fast O(1) existence check for a per-check encrypted snapshot file (no decryption needed). */
    static boolean hasPaycheckSnapshot(Context context, String stmtId) {
        if (context == null) return false;
        String fname = sanitizeSnapshotFilename(stmtId);
        if (fname == null) return false;
        File target = new File(context.getFilesDir(), fname);
        return target.exists() && target.length() > 32;
    }

    private static SecretKey getOrCreateVaultKey() throws Exception {
        KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
        ks.load(null);
        if (ks.containsAlias(VAULT_KEY_ALIAS)) {
            KeyStore.Entry entry = ks.getEntry(VAULT_KEY_ALIAS, null);
            if (entry instanceof KeyStore.SecretKeyEntry) {
                return ((KeyStore.SecretKeyEntry) entry).getSecretKey();
            }
        }
        KeyGenerator keyGen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER);
        KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                VAULT_KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT
        )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build();
        keyGen.init(spec);
        return keyGen.generateKey();
    }

    private static String encryptSensitiveContent(String filename, String plaintext) {
        if (plaintext == null || plaintext.isEmpty() || !isSensitiveEncryptedFile(filename)) {
            return plaintext;
        }
        try {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.ENCRYPT_MODE, getOrCreateVaultKey());
            byte[] iv = cipher.getIV();
            byte[] ct = cipher.doFinal(plaintext.getBytes(StandardCharsets.UTF_8));
            byte[] combined = new byte[iv.length + ct.length];
            System.arraycopy(iv, 0, combined, 0, iv.length);
            System.arraycopy(ct, 0, combined, iv.length, ct.length);
            return ENC_PREFIX + Base64.encodeToString(combined, Base64.NO_WRAP);
        } catch (Exception ignored) {
            // Fail closed: never silently write sensitive payroll/timecard JSON in plaintext
            return null;
        }
    }

    private static String decryptIfEncrypted(String raw) {
        if (raw == null || !raw.startsWith(ENC_PREFIX)) {
            return raw != null ? raw : "";
        }
        try {
            byte[] combined = Base64.decode(raw.substring(ENC_PREFIX.length()), Base64.NO_WRAP);
            if (combined.length <= GCM_IV_BYTES) {
                return "";
            }
            byte[] iv = new byte[GCM_IV_BYTES];
            byte[] ct = new byte[combined.length - GCM_IV_BYTES];
            System.arraycopy(combined, 0, iv, 0, GCM_IV_BYTES);
            System.arraycopy(combined, GCM_IV_BYTES, ct, 0, ct.length);
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateVaultKey(), new GCMParameterSpec(GCM_TAG_BITS, iv));
            return new String(cipher.doFinal(ct), StandardCharsets.UTF_8);
        } catch (Exception ignored) {
            return "";
        }
    }

    /** Resolves the configured portal base URL from portal_config.json or encoded default. */
    static String getPortalBaseUrl(Context context) {
        try {
            File f = new File(context.getFilesDir(), PORTAL_CFG_FILENAME);
            if (f.exists()) {
                byte[] b = readFileFully(f);
                if (b.length > 0) {
                    JSONObject obj = new JSONObject(new String(b, StandardCharsets.UTF_8));
                    String base = obj.optString("base_url", "").trim();
                    if (!base.isEmpty() && base.toLowerCase(Locale.US).startsWith("https://")) {
                        return stripTrailingSlash(base);
                    }
                }
            }
        } catch (Exception ignored) {}
        String decoded = new String(
                Base64.decode(DEFAULT_PORTAL_BASE_B64, Base64.DEFAULT),
                StandardCharsets.UTF_8
        );
        return stripTrailingSlash(decoded);
    }

    /** Returns the full portal Time Card Viewer URL. */
    static String getTimecardPortalUrl(Context context) {
        return getPortalBaseUrl(context) + DEFAULT_TIMECARD_PATH;
    }

    /** Returns the full portal Time Off Viewer URL. */
    static String getTimeoffPortalUrl(Context context) {
        return getPortalBaseUrl(context) + DEFAULT_TIMEOFF_PATH;
    }

    /** Returns the portal SSO entry URL for Dayforce paychecks. */
    static String getPaycheckPortalUrl(Context context) {
        String path = new String(
                Base64.decode(DEFAULT_PAYCHECK_PATH_B64, Base64.DEFAULT),
                StandardCharsets.UTF_8
        );
        return getPortalBaseUrl(context) + path;
    }

    /** Returns the legacy historical paycheck archive portal URL (2020-2025). */
    static String getLegacyPaycheckPortalUrl() {
        return new String(
                Base64.decode(LEGACY_PAYCHECK_URL_B64, Base64.DEFAULT),
                StandardCharsets.UTF_8
        );
    }

    private static String stripTrailingSlash(String url) {
        String out = url == null ? "" : url.trim();
        while (out.endsWith("/")) {
            out = out.substring(0, out.length() - 1);
        }
        return out;
    }

    /** Reads an entire file stream safely without mid-UTF-8 buffer splits. */
    static byte[] readFileFully(File file) throws IOException {
        int initialCap = (int) Math.min(Math.max(file.length(), 1024L), 16L * 1024L * 1024L);
        try (FileInputStream fis = new FileInputStream(file);
             ByteArrayOutputStream bos = new ByteArrayOutputStream(initialCap)) {
            byte[] buf = new byte[8192];
            int n;
            while ((n = fis.read(buf)) != -1) {
                bos.write(buf, 0, n);
            }
            return bos.toByteArray();
        }
    }

    /** Reads a UTF-8 file inside app filesDir under the shared file lock, transparently decrypting AES-256-GCM vaults. */
    static String readFileString(Context context, String filename) {
        synchronized (FILE_LOCK) {
            try {
                File f = new File(context.getFilesDir(), filename);
                if (!f.exists() || f.length() == 0) return "";
                String raw = new String(readFileFully(f), StandardCharsets.UTF_8);
                return decryptIfEncrypted(raw);
            } catch (Exception ignored) {}
            return "";
        }
    }

    /** Atomically writes UTF-8 text to a file in app filesDir, encrypting sensitive store/archive JSON with Android Keystore AES-256-GCM. */
    static void writeTextFileAtomic(Context context, String filename, String content) {
        if (content == null) return;
        synchronized (FILE_LOCK) {
            File target = new File(context.getFilesDir(), filename);
            File tmp = new File(context.getFilesDir(), filename + ".tmp");
            String payload = encryptSensitiveContent(filename, content);
            if (payload == null) return;
            byte[] bytes = payload.getBytes(StandardCharsets.UTF_8);
            try (FileOutputStream fos = new FileOutputStream(tmp, false)) {
                fos.write(bytes);
                fos.flush();
                try { fos.getFD().sync(); } catch (Exception ignoredSync) {}
            } catch (Exception ignored) {
                // Fail safe: never overwrite an existing good encrypted vault on temp write I/O error
                try { tmp.delete(); } catch (Exception ignoredDel) {}
                return;
            }
            if (!tmp.renameTo(target)) {
                try (FileOutputStream fos = new FileOutputStream(target, false)) {
                    fos.write(bytes);
                    fos.flush();
                    try { fos.getFD().sync(); } catch (Exception ignoredSync2) {}
                } catch (Exception ignored) {}
                tmp.delete();
            }
        }
    }

    /** Returns the store file modification timestamp in epoch millis, or 0 if not created yet. */
    static long getStoreLastModified(Context context) {
        File f = new File(context.getFilesDir(), STORE_FILENAME);
        return f.exists() ? f.lastModified() : 0L;
    }

    /**
     * Returns true ONLY when the URL path itself targets Time Card Viewer or Time Off Viewer (or about:blank).
     * Never matches /welcome.html, /login, federated SSO hosts, or SSO URLs that merely carry viewer paths in query params.
     */
    static boolean isTimecardOrTimeoffViewerUrl(String url) {
        if (url == null || url.trim().isEmpty()) return true;
        String lower = url.trim().toLowerCase(Locale.US);
        if ("about:blank".equals(lower)) return true;

        int qIdx = lower.indexOf('?');
        int hIdx = lower.indexOf('#');
        int cut = lower.length();
        if (qIdx >= 0 && qIdx < cut) cut = qIdx;
        if (hIdx >= 0 && hIdx < cut) cut = hIdx;
        String withoutQuery = lower.substring(0, cut);

        if (withoutQuery.contains("microsoftonline.com")
                || withoutQuery.contains("login.live.com")
                || withoutQuery.contains("login.windows.net")
                || withoutQuery.contains("/oauth")
                || withoutQuery.contains("/saml")
                || withoutQuery.contains("/idp/")) {
            return false;
        }

        String pathOnly = withoutQuery;
        int schemeIdx = withoutQuery.indexOf("://");
        if (schemeIdx >= 0) {
            int slashIdx = withoutQuery.indexOf('/', schemeIdx + 3);
            pathOnly = slashIdx >= 0 ? withoutQuery.substring(slashIdx) : "/";
        }
        try {
            Uri parsed = Uri.parse(url.trim());
            if (parsed.getPath() != null && !parsed.getPath().isEmpty()) {
                pathOnly = parsed.getPath().toLowerCase(Locale.US);
            }
        } catch (Exception ignored) {}

        return pathOnly.contains("/time-card-viewer")
                || pathOnly.contains("/time-off-viewer")
                || pathOnly.contains("/view-paycheck-dayforce")
                || withoutQuery.contains("dayforcehcm.com")
                || withoutQuery.contains("vpaychk.");
    }

    /** Returns true when a URL is the Time Card / Time Off Viewer destination page (never login/welcome pages). */
    static boolean isPortalDestinationUrl(Context context, String url) {
        return isTimecardOrTimeoffViewerUrl(url);
    }

    /** Safely quotes a Java string for inline WebView JavaScript evaluation. */
    static String quoteForJs(String s) {
        String quoted = JSONObject.quote(s != null ? s : "");
        return quoted.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029");
    }

    /** Unquotes a JSON-encoded string returned by WebView.evaluateJavascript. */
    static String unquoteJsString(String raw) {
        if (raw == null || "null".equals(raw)) return "";
        try {
            Object v = new org.json.JSONTokener(raw).nextValue();
            return v instanceof String ? (String) v : String.valueOf(v);
        } catch (Exception e) {
            return raw;
        }
    }

    /** Persists or clears the local authentication marker flag cleanly. */
    static void setAuthenticatedFlag(Context context, boolean authenticated) {
        synchronized (FILE_LOCK) {
            try {
                File f = new File(context.getFilesDir(), AUTH_MARKER_FILENAME);
                if (authenticated) {
                    try (FileOutputStream fos = new FileOutputStream(f, false)) {
                        fos.write("1".getBytes(StandardCharsets.UTF_8));
                        fos.flush();
                    }
                } else if (f.exists()) {
                    f.delete();
                }
                SharedPreferences.Editor ed = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                        .edit()
                        .putBoolean(PREF_AUTH_SESSION_EXPIRED, !authenticated);
                if (authenticated) {
                    ed.remove(PREF_SESSION_EXPIRED_NOTIFIED)
                      .putInt(PREF_SESSION_EXPIRED_STREAK, 0);
                }
                ed.apply();
            } catch (Exception ignored) {}
        }
    }

    /** Checks whether the user has a verified portal/SSO session marker or authenticated SSO cookies. */
    static boolean checkCookiesLoggedIn(Context context) {
        try {
            File authFlag = new File(context.getFilesDir(), AUTH_MARKER_FILENAME);
            if (authFlag.exists()) {
                return true;
            }
            boolean sessionMarkedExpired = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    .getBoolean(PREF_AUTH_SESSION_EXPIRED, false);
            if (sessionMarkedExpired) {
                return false;
            }
            CookieManager cm = CookieManager.getInstance();
            String portalCookies = cm.getCookie(getPortalBaseUrl(context));
            String ssoCookies = cm.getCookie("https://login.microsoftonline.com");
            // Only match real authenticated session cookies, never unauthenticated visitor/analytics cookies
            boolean hasPortalAuth = portalCookies != null && portalCookies.contains("user_firstName");
            boolean hasSsoAuth = ssoCookies != null && (
                    ssoCookies.contains("ESTSAUTHPERSISTENT")
                            || ssoCookies.contains("ESTSAUTH=")
            );
            return hasPortalAuth || hasSsoAuth;
        } catch (Exception e) {
            return false;
        }
    }

    private static final String PINNED_REPO_SLUG = "solotreason/tvc";

    /** Strictly validates that an OTA/APK URL uses HTTPS on an official GitHub / jsDelivr release host pinned to this repo. */
    static boolean isAllowedOtaUrl(String rawUrl) {
        if (rawUrl == null || rawUrl.trim().isEmpty()) return false;
        try {
            Uri uri = Uri.parse(rawUrl.trim());
            String scheme = uri.getScheme() != null ? uri.getScheme().toLowerCase(Locale.US) : "";
            String host = uri.getHost() != null ? uri.getHost().toLowerCase(Locale.US) : "";
            String path = uri.getPath() != null ? uri.getPath().toLowerCase(Locale.US) : "";
            if (!"https".equals(scheme) || host.isEmpty()) return false;
            if ("github.com".equals(host) || "raw.githubusercontent.com".equals(host)) {
                return path.startsWith("/" + PINNED_REPO_SLUG + "/");
            }
            if ("cdn.jsdelivr.net".equals(host)) {
                return path.startsWith("/gh/" + PINNED_REPO_SLUG + "@");
            }
            // GitHub Releases signed redirect asset CDN hosts
            return "objects.githubusercontent.com".equals(host)
                    || "release-assets.githubusercontent.com".equals(host)
                    || "github-releases.githubusercontent.com".equals(host);
        } catch (Exception ignored) {
            return false;
        }
    }

    /** Applies common hardened WebView defaults shared across foreground and headless scraper views. */
    @SuppressLint("SetJavaScriptEnabled")
    static void setupWebViewDefaults(WebView webView) {
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        settings.setUserAgentString(USER_AGENT_MOBILE);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            disableLegacyFileUrlAccess(settings);
        }
        settings.setGeolocationEnabled(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
    }

    @SuppressWarnings("deprecation")
    private static void disableLegacyFileUrlAccess(WebSettings settings) {
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
    }

    /** Returns true if a URL is a non-essential background image, font, or analytics script. */
    static boolean isBlockedBackgroundAsset(String rawUrl) {
        if (rawUrl == null) return false;
        String url = rawUrl.toLowerCase();
        return url.endsWith(".png") || url.endsWith(".jpg") || url.endsWith(".jpeg")
                || url.endsWith(".gif") || url.endsWith(".woff2") || url.endsWith(".woff")
                || url.endsWith(".ttf") || url.contains("tealium") || url.contains("adroll")
                || url.contains("doubleclick") || url.contains("google-analytics")
                || url.contains("demdex") || url.contains("hotjar") || url.contains("optimizely");
    }

    /** Returns an empty text/plain WebResourceResponse for blocked background assets. */
    static WebResourceResponse emptyAssetResponse() {
        return new WebResourceResponse(
                "text/plain",
                "UTF-8",
                new ByteArrayInputStream(new byte[0])
        );
    }

    private static WebResourceResponse buildHardenedAssetResponse(String mimeType, InputStream is) {
        java.util.Map<String, String> headers = new LinkedHashMap<>();
        headers.put("X-Content-Type-Options", "nosniff");
        headers.put("X-Frame-Options", "DENY");
        headers.put("Referrer-Policy", "no-referrer");
        headers.put("Permissions-Policy", "camera=(), microphone=(), geolocation=()");
        if ("text/html".equals(mimeType)) {
            headers.put("Content-Security-Policy",
                    "default-src 'self'; "
                            + "script-src 'self'; "
                            + "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
                            + "font-src 'self' https://cdnjs.cloudflare.com; "
                            + "img-src 'self' data:; "
                            + "connect-src 'self'; "
                            + "object-src 'none'; "
                            + "base-uri 'self'; "
                            + "frame-ancestors 'none'");
        }
        return new WebResourceResponse(mimeType, "UTF-8", 200, "OK", headers, is);
    }

    /** Resolves an app asset from OTA local directory first, falling back to APK assets/www/. */
    static WebResourceResponse loadAppAssetResponse(Context context, String rawPath) {
        String path = rawPath;
        if (path == null || path.equals("/") || path.isEmpty()) {
            path = "/index.html";
        }
        if (path.startsWith("/static/")) {
            path = path.substring("/static".length());
        }
        String relPath = path.startsWith("/") ? path.substring(1) : path;
        if (relPath.contains("..") || relPath.contains("\\")) {
            return null;
        }

        // 1. Check OTA override directory (with canonical containment check against traversal)
        try {
            File otaDir = new File(context.getFilesDir(), OTA_DIR_NAME);
            File otaFile = new File(otaDir, relPath);
            String canonicalBase = otaDir.getCanonicalPath() + File.separator;
            String canonicalTarget = otaFile.getCanonicalPath();
            if (canonicalTarget.startsWith(canonicalBase)
                    && otaFile.exists() && otaFile.isFile() && otaFile.length() > 0) {
                return buildHardenedAssetResponse(getMimeType(relPath), new FileInputStream(otaFile));
            }
        } catch (Exception ignored) {}

        // 2. Fallback to bundled APK assets
        String assetPath = "www/" + relPath;
        try {
            InputStream is = context.getAssets().open(assetPath);
            return buildHardenedAssetResponse(getMimeType(assetPath), is);
        } catch (Exception e) {
            return null;
        }
    }

    /** Maps common web extensions to MIME types. */
    static String getMimeType(String path) {
        if (path.endsWith(".html")) return "text/html";
        if (path.endsWith(".css")) return "text/css";
        if (path.endsWith(".js")) return "application/javascript";
        if (path.endsWith(".json")) return "application/json";
        if (path.endsWith(".svg")) return "image/svg+xml";
        if (path.endsWith(".png")) return "image/png";
        if (path.endsWith(".jpg") || path.endsWith(".jpeg")) return "image/jpeg";
        if (path.endsWith(".ico")) return "image/x-icon";
        return "text/plain";
    }

    /** Auto-clicks KMSI / "Ask later" prompts strictly on Microsoft SSO login hosts only. */
    static void injectMicrosoftSecurityBypass(Context context, WebView view) {
        if (view == null) return;
        String currentUrl = view.getUrl();
        if (currentUrl == null) return;
        String lowerUrl = currentUrl.toLowerCase(Locale.US);
        if (!lowerUrl.contains("login.microsoftonline.com")
                && !lowerUrl.contains("login.live.com")
                && !lowerUrl.contains("mysignins.microsoft.com")
                && !lowerUrl.contains("login.windows.net")) {
            return;
        }
        String targetPortalUrl = JSONObject.quote(getTimecardPortalUrl(context));
        String bypassJs = "(function(){" +
                "  try {" +
                "    var skipSelectors = [" +
                "      '#btnAskLater', '#skipLink', 'a#skip', 'button#skip'," +
                "      'a[id*=\"AskLater\"]', 'button[id*=\"AskLater\"]', 'a[id*=\"skip\"]', 'button[id*=\"skip\"]'" +
                "    ];" +
                "    for (var i = 0; i < skipSelectors.length; i++) {" +
                "      var el = document.querySelector(skipSelectors[i]);" +
                "      if (el && el.offsetParent !== null) { el.click(); return 'CLICKED_SKIP_ID'; }" +
                "    }" +
                "    var links = Array.from(document.querySelectorAll('a, button, input[type=\"button\"], input[type=\"submit\"]'));" +
                "    for (var j = 0; j < links.length; j++) {" +
                "      var txt = (links[j].innerText || links[j].value || '').trim().toLowerCase();" +
                "      if (txt.indexOf('skip for now') !== -1 || txt.indexOf('ask later') !== -1 || txt.indexOf('skip setup') !== -1 || txt.indexOf('no thanks') !== -1) {" +
                "        links[j].click(); return 'CLICKED_SKIP_TEXT';" +
                "      }" +
                "    }" +
                "    var kmsiBtn = document.querySelector('#idSIButton9');" +
                "    var isKmsi = document.querySelector('#KmsiDescription') || document.querySelector('#idBtn_Back') || (document.body && document.body.innerText.toLowerCase().indexOf('stay signed in?') !== -1);" +
                "    if (kmsiBtn && isKmsi && kmsiBtn.offsetParent !== null) {" +
                "      kmsiBtn.click(); return 'CLICKED_KMSI';" +
                "    }" +
                "    var href = (window.location.href || '').toLowerCase();" +
                "    var bodyTxt = document.body ? (document.body.innerText || '').toLowerCase() : '';" +
                "    var isSecurityScreen = href.indexOf('mysignins.microsoft.com') !== -1 ||" +
                "                           bodyTxt.indexOf('more information required') !== -1 ||" +
                "                           bodyTxt.indexOf('keep your account secure') !== -1 ||" +
                "                           bodyTxt.indexOf('help us protect your account') !== -1 ||" +
                "                           bodyTxt.indexOf('secure your account') !== -1;" +
                "    if (isSecurityScreen && !window.__tvcSecurityRedirectScheduled) {" +
                "      window.__tvcSecurityRedirectScheduled = true;" +
                "      setTimeout(function() { window.location.href = " + targetPortalUrl + "; }, 800);" +
                "      return 'SECURITY_REDIRECT_SCHEDULED';" +
                "    }" +
                "  } catch(e) {}" +
                "  return 'NOOP';" +
                "})();";
        view.evaluateJavascript(bypassJs, null);
    }

    /** Creates the Daily Timecard Alerts notification channel on Android 8+. */
    static void setupNotificationChannel(Context context) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationManager nm = (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
                if (nm != null) {
                    NotificationChannel channel = new NotificationChannel(
                            NOTIFICATION_CHANNEL_ID,
                            "Daily Timecard Alerts",
                            NotificationManager.IMPORTANCE_HIGH
                    );
                    channel.setDescription("Notifications whenever a new daily timecard is posted");
                    nm.createNotificationChannel(channel);
                }
            }
        } catch (Exception ignored) {}
    }

    /** Reads the shared set of notified shift/audit/Option Day signatures under NOTIF_LOCK. */
    static Set<String> getNotifiedSignatures(Context context) {
        synchronized (NOTIF_LOCK) {
            try {
                SharedPreferences prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
                Set<String> stored = prefs.getStringSet(PREF_NOTIFIED_SIGNATURES, Collections.emptySet());
                return stored != null ? new HashSet<>(stored) : new HashSet<>();
            } catch (Exception ignored) {
                return new HashSet<>();
            }
        }
    }

    /** Persists the shared set of notified shift/audit/Option Day signatures under NOTIF_LOCK. */
    static void saveNotifiedSignatures(Context context, Set<String> signatures) {
        if (signatures == null) return;
        synchronized (NOTIF_LOCK) {
            try {
                SharedPreferences prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
                prefs.edit().putStringSet(PREF_NOTIFIED_SIGNATURES, new HashSet<>(signatures)).apply();
            } catch (Exception ignored) {}
        }
    }

    /**
     * Posts a native Android notification that deep-links into MainActivity for the given shift.
     * Keys notifId deterministically by weekEndDate|shiftDate so foreground & background updates for
     * the same shift date replace in-place rather than stacking duplicate notifications, and enforces
     * a shared cross-component deduplication guard across MainActivity and TimecardSyncJobService.
     */
    static void postShiftNotification(Context context, String title, String body, String weekEndDate, String shiftDate) {
        try {
            setupNotificationChannel(context);
            NotificationManager nm = (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm == null) return;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N && !nm.areNotificationsEnabled()) {
                return;
            }

            String safeTitle = (title != null && !title.trim().isEmpty()) ? title.trim() : "New Timecard Added";
            String safeBody = (body != null && !body.trim().isEmpty()) ? body.trim() : "A new daily timecard has been posted.";
            String normWeek = weekEndDate != null ? weekEndDate.trim() : "";
            String normShift = shiftDate != null ? shiftDate.trim() : "";

            String upperTitle = safeTitle.toUpperCase(Locale.US);
            String category;
            if (upperTitle.contains("TIMECARD & PUNCH") || upperTitle.contains("MORE UPDATE")) {
                category = "combined";
            } else if (upperTitle.contains("PUNCH") || upperTitle.contains("MODIFICATION")) {
                category = "punch";
            } else if (upperTitle.contains("OPTION")) {
                category = "option_day";
            } else {
                category = "complete";
            }

            synchronized (NOTIF_LOCK) {
                SharedPreferences prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
                long now = System.currentTimeMillis();
                long lastMs = prefs.getLong(PREF_LAST_NOTIF_MS, 0L);
                String lastKey = prefs.getString(PREF_LAST_NOTIF_KEY, "");
                String lastBodyHash = prefs.getString(PREF_LAST_NOTIF_BODY_HASH, "");

                String dedupKey = (!normShift.isEmpty() || !normWeek.isEmpty())
                        ? (normWeek + "|" + normShift + "|" + category)
                        : (safeTitle + "|" + safeBody);
                String bodyHash = String.valueOf((safeTitle + "|" + safeBody).hashCode());

                long elapsed = now - lastMs;
                if (elapsed >= 0L) {
                    if (dedupKey.equals(lastKey) && elapsed < CROSS_CALLER_NOTIF_DEDUP_MS) {
                        return;
                    }
                    if (bodyHash.equals(lastBodyHash) && elapsed < IDENTICAL_PAYLOAD_DEDUP_MS) {
                        return;
                    }
                }

                Set<String> sigs = new HashSet<>(prefs.getStringSet(PREF_NOTIFIED_SIGNATURES, Collections.emptySet()));
                boolean sigAdded = false;
                if (normShift.length() == 10 && normShift.charAt(4) == '-' && normShift.charAt(7) == '-') {
                    if ("option_day".equals(category)) {
                        sigAdded = sigs.add(normShift + "|option_day");
                    } else if ("complete".equals(category) || "combined".equals(category)) {
                        sigAdded = sigs.add(normShift + "|complete");
                    }
                }

                SharedPreferences.Editor editor = prefs.edit()
                        .putString(PREF_LAST_NOTIF_KEY, dedupKey)
                        .putString(PREF_LAST_NOTIF_BODY_HASH, bodyHash)
                        .putLong(PREF_LAST_NOTIF_MS, now);
                if (sigAdded && sigs.size() <= MAX_NOTIFIED_SIGNATURES) {
                    editor.putStringSet(PREF_NOTIFIED_SIGNATURES, sigs);
                }
                editor.apply();
            }

            String idSeed = !normShift.isEmpty()
                    ? (normWeek + "|" + normShift)
                    : (!normWeek.isEmpty() ? normWeek : "timecard_general_alert");
            int notifId = idSeed.hashCode() & 0x7fffffff;
            if (notifId == 0) notifId = 1;

            Intent intent = new Intent(context, MainActivity.class);
            intent.setAction("com.timecard.tracker.ACTION_FOCUS_SHIFT_" + notifId);
            intent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            if (!normWeek.isEmpty()) {
                intent.putExtra(EXTRA_WEEK_END_DATE, normWeek);
            }
            if (!normShift.isEmpty()) {
                intent.putExtra(EXTRA_SHIFT_DATE, normShift);
            }
            int flags = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;
            PendingIntent pendingIntent = PendingIntent.getActivity(context, notifId, intent, flags);

            Notification.Builder publicBuilder = new Notification.Builder(context, NOTIFICATION_CHANNEL_ID);
            publicBuilder.setSmallIcon(R.drawable.ic_stat_tvc)
                    .setColor(0xFFF59E0B)
                    .setContentTitle("TvC Timecard")
                    .setContentText("New timecard activity available. Unlock to view.");

            Notification.Builder builder = new Notification.Builder(context, NOTIFICATION_CHANNEL_ID);

            builder.setSmallIcon(R.drawable.ic_stat_tvc)
                    .setColor(0xFFF59E0B)
                    .setContentTitle(safeTitle)
                    .setContentText(safeBody)
                    .setStyle(new Notification.BigTextStyle().bigText(safeBody))
                    .setVisibility(Notification.VISIBILITY_PRIVATE)
                    .setPublicVersion(publicBuilder.build())
                    .setAutoCancel(true)
                    .setContentIntent(pendingIntent);

            nm.notify(notifId, builder.build());
        } catch (Exception ignored) {}
    }

    /** Cumulatively merges incoming archive JSON into timecard_archive_v1.json under FILE_LOCK. */
    static void mergeAndSaveArchiveJsonSync(Context context, String jsonInput) {
        if (jsonInput == null || jsonInput.trim().isEmpty()) return;
        synchronized (FILE_LOCK) {
            try {
                File f = new File(context.getFilesDir(), ARCHIVE_FILENAME);
                JSONObject incoming = new JSONObject(jsonInput);
                if (!f.exists() || f.length() == 0) {
                    writeTextFileAtomic(context, ARCHIVE_FILENAME, jsonInput);
                    return;
                }

                String existingStr = readFileString(context, ARCHIVE_FILENAME);
                if (existingStr.isEmpty()) {
                    writeTextFileAtomic(context, ARCHIVE_FILENAME, jsonInput);
                    return;
                }

                JSONObject existing = new JSONObject(existingStr);
                JSONObject combined = new JSONObject();

                String empId = incoming.optString("emp_id", "");
                if (empId.isEmpty()) empId = existing.optString("emp_id", "");
                combined.put("emp_id", empId);

                combined.put("archived_weeks", mergeWeekSummaries(
                        incoming.optJSONArray("archived_weeks"),
                        existing.optJSONArray("archived_weeks")
                ));
                combined.put("week_details", mergeWeekDetails(
                        incoming.optJSONObject("week_details"),
                        existing.optJSONObject("week_details")
                ));
                combined.put("audit_logs", mergeKeyedRecords(
                        incoming.optJSONArray("audit_logs"),
                        existing.optJSONArray("audit_logs"),
                        new String[]{"week_end_date", "date", "field_name", "old_value", "new_value"}
                ));
                combined.put("corrections", mergeKeyedRecords(
                        incoming.optJSONArray("corrections"),
                        existing.optJSONArray("corrections"),
                        new String[]{"timestamp", "item", "old_val", "new_val"}
                ));
                combined.put("paychecks", mergePaychecksArray(
                        incoming.optJSONArray("paychecks"),
                        existing.optJSONArray("paychecks")
                ));

                writeTextFileAtomic(context, ARCHIVE_FILENAME, combined.toString());
            } catch (Exception ignored) {}
        }
    }

    private static JSONArray mergeWeekSummaries(JSONArray incoming, JSONArray existing) {
        LinkedHashMap<String, JSONObject> map = new LinkedHashMap<>();
        putWeeksByEndDate(map, incoming, true);
        putWeeksByEndDate(map, existing, false);
        List<String> keys = new ArrayList<>(map.keySet());
        Collections.sort(keys, Collections.reverseOrder());
        JSONArray out = new JSONArray();
        for (String k : keys) {
            out.put(map.get(k));
        }
        return out;
    }

    private static void putWeeksByEndDate(LinkedHashMap<String, JSONObject> map, JSONArray arr, boolean overwrite) {
        if (arr == null) return;
        for (int i = 0; i < arr.length(); i++) {
            JSONObject obj = arr.optJSONObject(i);
            if (obj == null) continue;
            String wed = obj.optString("week_end_date", "");
            if (!wed.isEmpty() && (overwrite || !map.containsKey(wed))) {
                map.put(wed, obj);
            }
        }
    }

    private static JSONObject mergeWeekDetails(JSONObject incoming, JSONObject existing) {
        JSONObject out = new JSONObject();
        try {
            if (existing != null) {
                Iterator<String> exKeys = existing.keys();
                while (exKeys.hasNext()) {
                    String k = exKeys.next();
                    out.put(k, existing.get(k));
                }
            }
            if (incoming != null) {
                Iterator<String> inKeys = incoming.keys();
                while (inKeys.hasNext()) {
                    String k = inKeys.next();
                    out.put(k, incoming.get(k));
                }
            }
        } catch (Exception ignored) {}
        return out;
    }

    private static JSONArray mergeKeyedRecords(JSONArray incoming, JSONArray existing, String[] keyFields) {
        LinkedHashMap<String, JSONObject> map = new LinkedHashMap<>();
        putKeyedItems(map, incoming, keyFields, true);
        putKeyedItems(map, existing, keyFields, false);
        JSONArray out = new JSONArray();
        for (JSONObject item : map.values()) {
            out.put(item);
        }
        return out;
    }

    private static void putKeyedItems(LinkedHashMap<String, JSONObject> map, JSONArray arr, String[] keyFields, boolean overwrite) {
        if (arr == null) return;
        for (int i = 0; i < arr.length(); i++) {
            JSONObject obj = arr.optJSONObject(i);
            if (obj == null) continue;
            StringBuilder sb = new StringBuilder();
            for (int f = 0; f < keyFields.length; f++) {
                if (f > 0) sb.append('|');
                sb.append(obj.optString(keyFields[f], ""));
            }
            String k = sb.toString();
            if (overwrite || !map.containsKey(k)) {
                map.put(k, obj);
            }
        }
    }

    private static JSONArray mergePaychecksArray(JSONArray incoming, JSONArray existing) {
        LinkedHashMap<String, JSONObject> map = new LinkedHashMap<>();
        putPaychecks(map, existing);
        putPaychecks(map, incoming);
        // Deduplicate synthetic DF-* fallback IDs when a real numeric statement_id exists for the same pay_date + check_type + net_pay
        LinkedHashMap<String, JSONObject> byFp = new LinkedHashMap<>();
        for (JSONObject p : map.values()) {
            String sid = p.optString("statement_id", "").trim();
            String pd = p.optString("pay_date", "").trim();
            String ct = p.optString("check_type", "Normal").trim().toLowerCase(Locale.US);
            String net = String.format(Locale.US, "%.2f", p.optDouble("net_pay", 0.0));
            String fp = pd + "|" + ct + "|" + net;
            boolean isSyn = sid.startsWith("DF-");
            if (!byFp.containsKey(fp)) {
                byFp.put(fp, p);
            } else {
                JSONObject prev = byFp.get(fp);
                boolean prevSyn = prev != null && prev.optString("statement_id", "").trim().startsWith("DF-");
                if (prevSyn && !isSyn) {
                    byFp.put(fp, p);
                } else if (!prevSyn && isSyn) {
                    // Keep real numeric statement ID
                } else {
                    byFp.put(fp + "|" + sid, p);
                }
            }
        }
        List<JSONObject> list = new ArrayList<>(byFp.values());
        Collections.sort(list, (a, b) -> {
            String ka = a.optString("pay_date", "") + "|" + a.optString("statement_id", "");
            String kb = b.optString("pay_date", "") + "|" + b.optString("statement_id", "");
            return kb.compareTo(ka);
        });
        JSONArray out = new JSONArray();
        for (JSONObject item : list) {
            out.put(item);
        }
        return out;
    }

    private static void putPaychecks(LinkedHashMap<String, JSONObject> map, JSONArray arr) {
        if (arr == null) return;
        for (int i = 0; i < arr.length(); i++) {
            JSONObject obj = arr.optJSONObject(i);
            if (obj == null) continue;
            String sid = obj.optString("statement_id", "").trim();
            if (sid.isEmpty()) continue;
            JSONObject prev = map.get(sid);
            if (prev == null) {
                map.put(sid, obj);
            } else {
                // Prefer non-zero breakdown fields so summary-only refreshes never erase details
                try {
                    JSONObject merged = new JSONObject(prev.toString());
                    Iterator<String> keys = obj.keys();
                    while (keys.hasNext()) {
                        String k = keys.next();
                        Object v = obj.opt(k);
                        if (v instanceof Number) {
                            if (Math.abs(((Number) v).doubleValue()) > 0.0001 || merged.optDouble(k, 0.0) == 0.0) {
                                merged.put(k, v);
                            }
                        } else if (v instanceof JSONObject) {
                            JSONObject inObj = (JSONObject) v;
                            JSONObject exObj = merged.optJSONObject(k);
                            if (exObj == null) {
                                merged.put(k, inObj);
                            } else if (inObj.length() > 0) {
                                JSONObject deep = new JSONObject(exObj.toString());
                                Iterator<String> subKeys = inObj.keys();
                                while (subKeys.hasNext()) {
                                    String sk = subKeys.next();
                                    Object sv = inObj.opt(sk);
                                    if (sv instanceof JSONArray) {
                                        if (((JSONArray) sv).length() > 0 || !deep.has(sk)) {
                                            deep.put(sk, sv);
                                        }
                                    } else if (sv != null && !sv.toString().trim().isEmpty()) {
                                        deep.put(sk, sv);
                                    }
                                }
                                merged.put(k, deep);
                            }
                        } else if (v != null && !v.toString().trim().isEmpty()) {
                            String svStr = v.toString().trim();
                            if ("pay_date".equals(k)) {
                                // Never let Dayforce's 1969-12-31 epoch-zero Summary tab overwrite a real >= 2000 pay_date
                                if (svStr.length() >= 4) {
                                    try {
                                        int yr = Integer.parseInt(svStr.substring(0, 4));
                                        if (yr < 2000) continue;
                                    } catch (Exception ignoredYr) {}
                                }
                            } else if ("pay_period".equals(k) && ("0".equals(svStr) || "-".equals(svStr))) {
                                continue;
                            }
                            merged.put(k, v);
                        }
                    }
                    map.put(sid, merged);
                } catch (Exception ignored) {
                    map.put(sid, obj);
                }
            }
        }
    }

    /** Clears cached background sync timestamps, fingerprints, and notification dedup state cleanly on logout. */
    static void clearBackgroundSyncPrefs(Context context) {
        synchronized (NOTIF_LOCK) {
            try {
                context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                        .edit()
                        .remove(PREF_LAST_BG_SYNC_MS)
                        .remove(PREF_LAST_PAGE_FINGERPRINT)
                        .remove(PREF_LAST_TIMEOFF_SYNC_MS)
                        .remove(PREF_LAST_TIMEOFF_FINGERPRINT)
                        .remove(PREF_LAST_ROLLOVER_SYNC_MS)
                        .remove(PREF_BG_CONSECUTIVE_FAILURES)
                        .remove(PREF_BG_COOLDOWN_UNTIL_MS)
                        .remove(PREF_AUTH_SESSION_EXPIRED)
                        .remove(PREF_SESSION_EXPIRED_NOTIFIED)
                        .remove(PREF_SESSION_EXPIRED_STREAK)
                        .remove(PREF_NOTIFIED_SIGNATURES)
                        .remove(PREF_LAST_NOTIF_KEY)
                        .remove(PREF_LAST_NOTIF_BODY_HASH)
                        .remove(PREF_LAST_NOTIF_MS)
                        .apply();
            } catch (Exception ignored) {}
        }
    }

    /** Returns true if Android battery optimization is disabled ("Unrestricted") for this app. */
    static boolean isIgnoringBatteryOptimizations(Context context) {
        try {
            PowerManager pm = (PowerManager) context.getSystemService(Context.POWER_SERVICE);
            return pm == null || pm.isIgnoringBatteryOptimizations(context.getPackageName());
        } catch (Exception e) {
            return true;
        }
    }

    /** Prompts the user to set battery usage to Unrestricted so closed-app sync isn't Doze-delayed. */
    @SuppressLint("BatteryLife")
    static void requestIgnoreBatteryOptimizations(Context context) {
        if (isIgnoringBatteryOptimizations(context)) return;
        try {
            Intent intent = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
            intent.setData(Uri.parse("package:" + context.getPackageName()));
            if (!(context instanceof android.app.Activity)) {
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            }
            context.startActivity(intent);
        } catch (Exception e) {
            try {
                Intent fallback = new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS);
                if (!(context instanceof android.app.Activity)) {
                    fallback.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                }
                context.startActivity(fallback);
            } catch (Exception ignored) {}
        }
    }

    // -------------------------------------------------------------------------
    // Zero-Knowledge MongoDB Cloud Vault Sync (Vercel API + PBKDF2-HMAC-SHA256 + AES-256-GCM)
    // Canonical Wire Format (MUST stay in lockstep with Desktop backend/cloud_sync_client.py):
    //   TVC_E2E_V1:<salt_b64_16B>:<iv_b64_12B>:<ciphertext_and_16B_gcm_tag_b64>
    //   KDF: PBKDF2-HMAC-SHA256, 150,000 iterations, 256-bit key, UTF-8 passphrase
    //   Cipher: AES-256-GCM, 12-byte IV, 16-byte auth tag, empty AAD
    //   Known-Answer Test vector verified in tests/test_mongo_cloud_sync.py.
    // -------------------------------------------------------------------------
    private static final String E2E_PREFIX = "TVC_E2E_V1:";
    private static final int E2E_PBKDF2_ITERS = 150_000;
    private static final int E2E_SALT_BYTES = 16;
    private static final int E2E_IV_BYTES = 12;

    static boolean isAllowedCloudSyncUrl(String url) {
        if (url == null) return false;
        try {
            Uri u = Uri.parse(url.trim());
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.US);
            String host = u.getHost() == null ? "" : u.getHost().toLowerCase(Locale.US);
            if ("https".equals(scheme) && !host.isEmpty()) return true;
            return "http".equals(scheme) && ("127.0.0.1".equals(host) || "localhost".equals(host));
        } catch (Exception e) {
            return false;
        }
    }

    private static SecretKeySpec deriveE2eKey(String passphrase, byte[] salt) throws Exception {
        PBEKeySpec spec = new PBEKeySpec(passphrase.toCharArray(), salt, E2E_PBKDF2_ITERS, 256);
        try {
            SecretKeyFactory skf = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256");
            byte[] raw = skf.generateSecret(spec).getEncoded();
            return new SecretKeySpec(raw, "AES");
        } finally {
            spec.clearPassword();
        }
    }

    static String encryptE2e(String plaintext, String passphrase) throws Exception {
        if (passphrase == null || passphrase.isEmpty()) {
            throw new IllegalArgumentException("Vault passphrase required");
        }
        SecureRandom rng = new SecureRandom();
        byte[] salt = new byte[E2E_SALT_BYTES];
        byte[] iv = new byte[E2E_IV_BYTES];
        rng.nextBytes(salt);
        rng.nextBytes(iv);
        SecretKeySpec key = deriveE2eKey(passphrase, salt);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, iv));
        byte[] ct = cipher.doFinal(plaintext.getBytes(StandardCharsets.UTF_8));
        return E2E_PREFIX
                + Base64.encodeToString(salt, Base64.NO_WRAP)
                + ":"
                + Base64.encodeToString(iv, Base64.NO_WRAP)
                + ":"
                + Base64.encodeToString(ct, Base64.NO_WRAP);
    }

    static String decryptE2e(String blob, String passphrase) throws Exception {
        if (blob == null || !blob.startsWith(E2E_PREFIX)) {
            throw new IllegalArgumentException("Invalid E2E ciphertext format");
        }
        if (passphrase == null || passphrase.isEmpty()) {
            throw new IllegalArgumentException("Vault passphrase required");
        }
        String[] parts = blob.substring(E2E_PREFIX.length()).split(":");
        if (parts.length != 3) {
            throw new IllegalArgumentException("Malformed E2E envelope");
        }
        byte[] salt = Base64.decode(parts[0], Base64.DEFAULT);
        byte[] iv = Base64.decode(parts[1], Base64.DEFAULT);
        byte[] ct = Base64.decode(parts[2], Base64.DEFAULT);
        if (salt.length != E2E_SALT_BYTES || iv.length != E2E_IV_BYTES || ct.length < 17) {
            throw new IllegalArgumentException("Invalid E2E parameters");
        }
        SecretKeySpec key = deriveE2eKey(passphrase, salt);
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, iv));
        byte[] pt = cipher.doFinal(ct);
        return new String(pt, StandardCharsets.UTF_8);
    }

    static String getCloudSyncConfigPublicJson(Context context) {
        try {
            JSONObject out = new JSONObject();
            String raw = readFileString(context, CLOUD_CFG_FILENAME);
            if (raw != null && !raw.trim().isEmpty()) {
                JSONObject cfg = new JSONObject(raw);
                String url = stripTrailingSlash(cfg.optString("url", ""));
                String token = cfg.optString("token", "").trim();
                String pass = cfg.optString("passphrase", "").trim();
                out.put("configured", isAllowedCloudSyncUrl(url) && !token.isEmpty() && !pass.isEmpty());
                out.put("url", url);
                out.put("has_token", !token.isEmpty());
                out.put("has_passphrase", !pass.isEmpty());
                return out.toString();
            }
            out.put("configured", false);
            out.put("url", "");
            out.put("has_token", false);
            out.put("has_passphrase", false);
            return out.toString();
        } catch (Exception e) {
            return "{\"configured\":false,\"url\":\"\",\"has_token\":false,\"has_passphrase\":false}";
        }
    }

    static String saveCloudSyncConfig(Context context, String url, String token, String passphrase) {
        try {
            String cleanUrl = stripTrailingSlash(url == null ? "" : url.trim());
            String cleanToken = token == null ? "" : token.trim();
            String cleanPass = passphrase == null ? "" : passphrase.trim();

            if (cleanUrl.isEmpty() && cleanToken.isEmpty() && cleanPass.isEmpty()) {
                try { new File(context.getFilesDir(), CLOUD_CFG_FILENAME).delete(); } catch (Exception ignored) {}
                return "{\"success\":true,\"configured\":false,\"cleared\":true}";
            }

            try {
                String existingRaw = readFileString(context, CLOUD_CFG_FILENAME);
                if (existingRaw != null && !existingRaw.trim().isEmpty()) {
                    JSONObject existing = new JSONObject(existingRaw);
                    if (cleanToken.isEmpty()) cleanToken = existing.optString("token", "").trim();
                    if (cleanPass.isEmpty()) cleanPass = existing.optString("passphrase", "").trim();
                }
            } catch (Exception ignored) {}

            if (!isAllowedCloudSyncUrl(cleanUrl)) {
                return "{\"success\":false,\"error\":\"Sync URL must start with https://\"}";
            }
            if (cleanToken.isEmpty() || cleanPass.isEmpty()) {
                return "{\"success\":false,\"error\":\"Sync Token and Vault Passphrase are both required\"}";
            }

            JSONObject cfg = new JSONObject();
            cfg.put("url", cleanUrl);
            cfg.put("token", cleanToken);
            cfg.put("passphrase", cleanPass);
            writeTextFileAtomic(context, CLOUD_CFG_FILENAME, cfg.toString());
            return "{\"success\":true,\"configured\":true}";
        } catch (Exception e) {
            return "{\"success\":false,\"error\":\"Failed to save config\"}";
        }
    }

    private static final class CloudHttpResult {
        final int code;
        final String body;
        CloudHttpResult(int code, String body) {
            this.code = code;
            this.body = body;
        }
    }

    private static CloudHttpResult httpCloudRequest(String method, String urlStr, String token, String jsonBody) throws Exception {
        final int maxRetries = 2;
        Exception lastEx = null;
        for (int attempt = 0; attempt <= maxRetries; attempt++) {
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL(urlStr).openConnection();
                conn.setRequestMethod(method);
                conn.setConnectTimeout(15_000);
                conn.setReadTimeout(25_000);
                conn.setInstanceFollowRedirects(false);
                conn.setRequestProperty("Authorization", "Bearer " + token);
                conn.setRequestProperty("Accept", "application/json");
                conn.setRequestProperty("User-Agent", "TvC-Android/2.27.0");
                if (jsonBody != null) {
                    conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                    conn.setDoOutput(true);
                    byte[] outBytes = jsonBody.getBytes(StandardCharsets.UTF_8);
                    try (OutputStream os = conn.getOutputStream()) {
                        os.write(outBytes);
                    }
                }
                int code = conn.getResponseCode();
                InputStream is = (code >= 200 && code < 300) ? conn.getInputStream() : conn.getErrorStream();
                String body = "";
                if (is != null) {
                    try {
                        ByteArrayOutputStream baos = new ByteArrayOutputStream();
                        byte[] buf = new byte[8192];
                        int n;
                        int total = 0;
                        while ((n = is.read(buf)) != -1) {
                            total += n;
                            if (total > 16 * 1024 * 1024) break;
                            baos.write(buf, 0, n);
                        }
                        body = new String(baos.toByteArray(), StandardCharsets.UTF_8);
                    } finally {
                        try { is.close(); } catch (Exception ignored) {}
                    }
                }
                if ((code == 502 || code == 503 || code == 504) && attempt < maxRetries) {
                    try { Thread.sleep(500L * (1L << attempt) + (long) (Math.random() * 200)); } catch (InterruptedException ie) { Thread.currentThread().interrupt(); }
                    continue;
                }
                return new CloudHttpResult(code, body);
            } catch (Exception ex) {
                lastEx = ex;
                if (attempt < maxRetries) {
                    try { Thread.sleep(500L * (1L << attempt) + (long) (Math.random() * 200)); } catch (InterruptedException ie) { Thread.currentThread().interrupt(); }
                    continue;
                }
                throw ex;
            } finally {
                if (conn != null) conn.disconnect();
            }
        }
        throw lastEx != null ? lastEx : new RuntimeException("Cloud HTTP request failed");
    }

    static String syncWithCloudVault(Context context) {
        try {
            String cfgRaw = readFileString(context, CLOUD_CFG_FILENAME);
            if (cfgRaw == null || cfgRaw.trim().isEmpty()) {
                return "{\"success\":false,\"configured\":false,\"error\":\"Cloud Vault not configured\"}";
            }
            JSONObject cfg = new JSONObject(cfgRaw);
            String baseUrl = stripTrailingSlash(cfg.optString("url", ""));
            String token = cfg.optString("token", "").trim();
            String passphrase = cfg.optString("passphrase", "").trim();
            if (!isAllowedCloudSyncUrl(baseUrl) || token.isEmpty() || passphrase.isEmpty()) {
                return "{\"success\":false,\"configured\":false,\"error\":\"Incomplete Cloud Vault settings\"}";
            }

            // 1. Pull remote encrypted vault + remote snapshot IDs
            CloudHttpResult getRes = httpCloudRequest("GET", baseUrl + "/api/v1/vault", token, null);
            if (getRes.code != 200 || getRes.body == null || getRes.body.isEmpty()) {
                return "{\"success\":false,\"configured\":true,\"error\":\"Cloud pull failed (HTTP " + getRes.code + ")\"}";
            }
            JSONObject remotePayload = new JSONObject(getRes.body);
            JSONObject remoteVault = new JSONObject();
            String remoteCt = remotePayload.optString("ciphertext", "").trim();
            if (!remoteCt.isEmpty()) {
                try {
                    remoteVault = new JSONObject(decryptE2e(remoteCt, passphrase));
                } catch (Exception decEx) {
                    return "{\"success\":false,\"configured\":true,\"error\":\"Decryption failed — check Vault Passphrase\"}";
                }
            }
            Set<String> remoteSnapIds = new HashSet<>();
            JSONArray snapIdsArr = remotePayload.optJSONArray("snapshot_ids");
            if (snapIdsArr != null) {
                for (int i = 0; i < snapIdsArr.length(); i++) {
                    String sid = snapIdsArr.optString(i, "").trim();
                    if (!sid.isEmpty()) remoteSnapIds.add(sid);
                }
            }

            // 2. Load local archive vault
            JSONObject localVault = new JSONObject();
            String localArchRaw = readFileString(context, ARCHIVE_FILENAME);
            if (localArchRaw != null && !localArchRaw.trim().isEmpty()) {
                try {
                    localVault = new JSONObject(localArchRaw);
                } catch (Exception ignored) {}
            }

            // 3. Merge local + remote vaults
            String empId = localVault.optString("emp_id", "").trim();
            if (empId.isEmpty()) empId = remoteVault.optString("emp_id", "").trim();

            LinkedHashMap<String, JSONObject> weeksMap = new LinkedHashMap<>();
            for (JSONArray src : new JSONArray[]{ remoteVault.optJSONArray("archived_weeks"), localVault.optJSONArray("archived_weeks") }) {
                if (src == null) continue;
                for (int i = 0; i < src.length(); i++) {
                    JSONObject w = src.optJSONObject(i);
                    if (w != null && !w.optString("week_end_date", "").isEmpty()) {
                        weeksMap.put(w.optString("week_end_date"), w);
                    }
                }
            }
            List<JSONObject> weeksList = new ArrayList<>(weeksMap.values());
            Collections.sort(weeksList, (a, b) -> b.optString("week_end_date", "").compareTo(a.optString("week_end_date", "")));
            JSONArray mergedWeeks = new JSONArray();
            for (JSONObject w : weeksList) mergedWeeks.put(w);

            JSONObject mergedDetails = new JSONObject();
            for (JSONObject ds : new JSONObject[]{ remoteVault.optJSONObject("week_details"), localVault.optJSONObject("week_details") }) {
                if (ds == null) continue;
                Iterator<String> it = ds.keys();
                while (it.hasNext()) {
                    String k = it.next();
                    JSONObject val = ds.optJSONObject(k);
                    if (val != null) mergedDetails.put(k, val);
                }
            }

            LinkedHashMap<String, JSONObject> auditsMap = new LinkedHashMap<>();
            for (JSONArray src : new JSONArray[]{ remoteVault.optJSONArray("audit_logs"), localVault.optJSONArray("audit_logs") }) {
                if (src == null) continue;
                for (int i = 0; i < src.length(); i++) {
                    JSONObject a = src.optJSONObject(i);
                    if (a == null) continue;
                    String key = a.optString("week_end_date") + "|" + a.optString("date") + "|"
                            + a.optString("field_name") + "|" + a.optString("old_value") + "|" + a.optString("new_value");
                    auditsMap.put(key, a);
                }
            }
            JSONArray mergedAudits = new JSONArray();
            for (JSONObject a : auditsMap.values()) mergedAudits.put(a);

            LinkedHashMap<String, JSONObject> corrsMap = new LinkedHashMap<>();
            for (JSONArray src : new JSONArray[]{ remoteVault.optJSONArray("corrections"), localVault.optJSONArray("corrections") }) {
                if (src == null) continue;
                for (int i = 0; i < src.length(); i++) {
                    JSONObject c = src.optJSONObject(i);
                    if (c == null) continue;
                    String ed = c.optString("edited_by", "").trim();
                    if ("more_vert".equalsIgnoreCase(ed) || "more vert".equalsIgnoreCase(ed)) {
                        ed = "";
                        c.put("edited_by", "");
                    }
                    String key = c.optString("timestamp") + "|" + c.optString("item") + "|"
                            + c.optString("old_val") + "|" + c.optString("new_val");
                    JSONObject prev = corrsMap.get(key);
                    String prevEd = prev != null ? prev.optString("edited_by", "").trim() : "";
                    if (prev == null || (!ed.isEmpty() && prevEd.isEmpty())) {
                        corrsMap.put(key, c);
                    }
                }
            }
            JSONArray mergedCorrs = new JSONArray();
            for (JSONObject c : corrsMap.values()) mergedCorrs.put(c);

            LinkedHashMap<String, JSONObject> pcMap = new LinkedHashMap<>();
            for (JSONArray src : new JSONArray[]{ remoteVault.optJSONArray("paychecks"), localVault.optJSONArray("paychecks") }) {
                if (src == null) continue;
                for (int i = 0; i < src.length(); i++) {
                    JSONObject p = src.optJSONObject(i);
                    if (p == null) continue;
                    String sid = p.optString("statement_id", "").trim();
                    if (sid.isEmpty()) continue;
                    JSONObject existing = pcMap.get(sid);
                    if (existing == null || p.optDouble("gross_pay", 0.0) >= existing.optDouble("gross_pay", 0.0)) {
                        pcMap.put(sid, p);
                    }
                }
            }
            List<JSONObject> pcList = new ArrayList<>(pcMap.values());
            Collections.sort(pcList, (a, b) -> {
                int cmp = b.optString("pay_date", "").compareTo(a.optString("pay_date", ""));
                return cmp != 0 ? cmp : b.optString("statement_id", "").compareTo(a.optString("statement_id", ""));
            });

            // 4. Sync per-check PDF snapshots
            int snapsUploaded = 0;
            int snapsDownloaded = 0;
            for (JSONObject p : pcList) {
                String sid = p.optString("statement_id", "").trim();
                if (!sid.matches("^[A-Za-z0-9_.-]{1,64}$")) continue;
                String snapFile = SNAPSHOT_PREFIX + sid + SNAPSHOT_SUFFIX;
                String localImg = readFileString(context, snapFile);
                boolean hasLocalSnap = localImg != null && localImg.startsWith("data:image/");
                if (hasLocalSnap && !remoteSnapIds.contains(sid)) {
                    try {
                        JSONObject body = new JSONObject();
                        body.put("ciphertext", encryptE2e(localImg, passphrase));
                        CloudHttpResult putSnap = httpCloudRequest("PUT", baseUrl + "/api/v1/snapshots/" + sid, token, body.toString());
                        if (putSnap.code == 200) {
                            snapsUploaded++;
                            remoteSnapIds.add(sid);
                        }
                    } catch (Exception ignored) {}
                } else if (!hasLocalSnap && remoteSnapIds.contains(sid)) {
                    try {
                        CloudHttpResult getSnap = httpCloudRequest("GET", baseUrl + "/api/v1/snapshots/" + sid, token, null);
                        if (getSnap.code == 200 && getSnap.body != null && !getSnap.body.isEmpty()) {
                            String snapCt = new JSONObject(getSnap.body).optString("ciphertext", "").trim();
                            if (!snapCt.isEmpty()) {
                                String imgPlain = decryptE2e(snapCt, passphrase);
                                if (imgPlain.startsWith("data:image/")) {
                                    writeTextFileAtomic(context, snapFile, imgPlain);
                                    snapsDownloaded++;
                                    JSONObject det = p.optJSONObject("details");
                                    if (det == null) det = new JSONObject();
                                    det.put("has_snapshot", true);
                                    p.put("details", det);
                                }
                            }
                        }
                    } catch (Exception ignored) {}
                }
            }

            JSONArray mergedPaychecks = new JSONArray();
            for (JSONObject p : pcList) {
                JSONObject pcCopy = new JSONObject(p.toString());
                JSONObject det = pcCopy.optJSONObject("details");
                if (det != null && det.has("statement_image")) {
                    String img = det.optString("statement_image", "");
                    if (img.startsWith("data:image/")) det.put("has_snapshot", true);
                    det.remove("statement_image");
                    pcCopy.put("details", det);
                }
                mergedPaychecks.put(pcCopy);
            }

            JSONObject mergedVault = new JSONObject();
            mergedVault.put("emp_id", empId);
            mergedVault.put("archived_weeks", mergedWeeks);
            mergedVault.put("week_details", mergedDetails);
            mergedVault.put("audit_logs", mergedAudits);
            mergedVault.put("corrections", mergedCorrs);
            mergedVault.put("paychecks", mergedPaychecks);

            // 5. Save merged archive locally & push encrypted vault to Vercel+MongoDB
            writeTextFileAtomic(context, ARCHIVE_FILENAME, mergedVault.toString());

            JSONObject putBody = new JSONObject();
            putBody.put("ciphertext", encryptE2e(mergedVault.toString(), passphrase));
            CloudHttpResult putRes = httpCloudRequest("PUT", baseUrl + "/api/v1/vault", token, putBody.toString());
            if (putRes.code != 200) {
                return "{\"success\":false,\"configured\":true,\"error\":\"Cloud push failed (HTTP " + putRes.code + ")\"}";
            }

            JSONObject res = new JSONObject();
            res.put("success", true);
            res.put("configured", true);
            res.put("weeks", mergedWeeks.length());
            res.put("paychecks", mergedPaychecks.length());
            res.put("snapshots_uploaded", snapsUploaded);
            res.put("snapshots_downloaded", snapsDownloaded);
            return res.toString();
        } catch (Exception e) {
            return "{\"success\":false,\"configured\":true,\"error\":\"Sync error: " + e.getClass().getSimpleName() + "\"}";
        }
    }
}


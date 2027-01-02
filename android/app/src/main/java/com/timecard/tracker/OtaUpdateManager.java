package com.timecard.tracker;

import android.content.Context;
import android.content.SharedPreferences;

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
import java.util.Locale;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

/**
 * Modular OTA update & APK verification helper extracted from MainActivity.
 * Centralizes SHA-256 integrity checks and Zip-Slip-safe bundle extraction.
 */
final class OtaUpdateManager {

    private static final String PREF_NOTIFIED_UPDATE_BUILD = "notified_update_build_v2";
    private static final String PREF_LAST_BG_UPDATE_CHECK_MS = "last_bg_update_check_ms_v1";
    private static final long BG_UPDATE_CHECK_COOLDOWN_MS = 15L * 60L * 1000L;

    private OtaUpdateManager() {}

    /**
     * Posts a one-time Android notification as soon as a newer APK or OTA release is detected.
     * Deduplicated by highest notified build number so each release alerts immediately once.
     */
    static void notifyIfNewUpdate(
            Context context,
            String remoteVersion,
            long remoteBuild,
            long remoteApkBuild,
            long localBuild,
            long localApkBuild
    ) {
        if (context == null) return;
        boolean apkUpdate = remoteApkBuild > localApkBuild;
        boolean otaUpdate = remoteBuild > localBuild;
        if (!apkUpdate && !otaUpdate) return;
        long targetBuild = Math.max(remoteBuild, remoteApkBuild);
        try {
            SharedPreferences prefs = context.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE);
            long lastNotified = prefs.getLong(PREF_NOTIFIED_UPDATE_BUILD, 0L);
            if (targetBuild <= lastNotified) return;
            prefs.edit().putLong(PREF_NOTIFIED_UPDATE_BUILD, targetBuild).apply();
            String safeVer = (remoteVersion != null && !remoteVersion.trim().isEmpty()) ? remoteVersion.trim() : String.valueOf(targetBuild);
            String title = "TvC Update Available (v" + safeVer + ")";
            String body = apkUpdate
                    ? "New app update v" + safeVer + " is ready to download & install. Tap to open TvC."
                    : "New TvC update v" + safeVer + " is available. Tap to open TvC and apply.";
            PortalHelper.postShiftNotification(context, title, body, "", "");
        } catch (Exception ignored) {}
    }

    /**
     * Lightweight (<1 KB, zero-WebView) closed-app GitHub Releases version check for TimecardSyncJobService.
     * Throttled to once per 15 minutes so updates notify promptly even while the app is closed.
     */
    static void checkAndNotifyBackgroundUpdate(final Context context, final long localApkBuild) {
        if (context == null) return;
        try {
            SharedPreferences prefs = context.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE);
            long now = System.currentTimeMillis();
            long lastCheck = prefs.getLong(PREF_LAST_BG_UPDATE_CHECK_MS, 0L);
            if (lastCheck > 0L && (now - lastCheck) < BG_UPDATE_CHECK_COOLDOWN_MS) {
                return;
            }
            prefs.edit().putLong(PREF_LAST_BG_UPDATE_CHECK_MS, now).apply();
        } catch (Exception ignored) {}

        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                SharedPreferences prefs = context.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE);
                String repo = prefs.getString("github_repo", "solotreason/TvC");
                if (repo == null || repo.trim().isEmpty() || !repo.contains("/")) repo = "solotreason/TvC";
                long localBuild = localApkBuild;
                try {
                    File metaFile = new File(context.getFilesDir(), "ota_version.json");
                    if (metaFile.isFile()) {
                        String rawMeta = PortalHelper.readFileString(context, "ota_version.json");
                        if (rawMeta != null && !rawMeta.isEmpty()) {
                            JSONObject meta = new JSONObject(rawMeta);
                            localBuild = Math.max(localApkBuild, meta.optLong("build", localApkBuild));
                        }
                    }
                } catch (Exception ignored) {}

                String urlStr = "https://github.com/" + repo.trim() + "/releases/latest/download/version.json?t=" + System.currentTimeMillis();
                conn = (HttpURLConnection) new URL(urlStr).openConnection();
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(6_000);
                conn.setReadTimeout(6_000);
                conn.setInstanceFollowRedirects(true);
                conn.setRequestProperty("User-Agent", "TvC-Android-Updater");
                conn.setRequestProperty("Cache-Control", "no-cache");
                if (conn.getResponseCode() != 200) return;

                String jsonStr;
                try (InputStream is = conn.getInputStream()) {
                    ByteArrayOutputStream baos = new ByteArrayOutputStream();
                    byte[] buf = new byte[4096];
                    int n;
                    int total = 0;
                    while ((n = is.read(buf)) != -1) {
                        total += n;
                        if (total > 65536) break;
                        baos.write(buf, 0, n);
                    }
                    jsonStr = new String(baos.toByteArray(), StandardCharsets.UTF_8);
                }
                JSONObject remote = new JSONObject(jsonStr);
                String remoteVer = remote.optString("version", "");
                long remoteBuild = remote.optLong("build", 0L);
                long remoteApkBuild = remote.optLong("apk_build", remoteBuild);
                notifyIfNewUpdate(context, remoteVer, remoteBuild, remoteApkBuild, localBuild, localApkBuild);
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
            }
        }, "tvc-bg-ota-check").start();
    }

    static String computeSha256Hex(File file) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        try (FileInputStream fis = new FileInputStream(file)) {
            byte[] buf = new byte[8192];
            int n;
            while ((n = fis.read(buf)) > 0) {
                digest.update(buf, 0, n);
            }
        }
        byte[] hash = digest.digest();
        StringBuilder sb = new StringBuilder(hash.length * 2);
        for (byte b : hash) {
            sb.append(String.format(Locale.US, "%02x", b));
        }
        return sb.toString();
    }

    static boolean isSha256Valid(File file, String expectedHex) {
        if (file == null || !file.isFile()) return false;
        if (expectedHex == null || expectedHex.trim().isEmpty()) return true;
        try {
            return expectedHex.trim().toLowerCase(Locale.US).equals(computeSha256Hex(file));
        } catch (Exception e) {
            return false;
        }
    }

    static void extractZipSafely(File zipFile, File destDir) throws IOException {
        if (!destDir.exists() && !destDir.mkdirs()) {
            throw new IOException("Could not create OTA target dir: " + destDir);
        }
        String canonicalDest = destDir.getCanonicalPath() + File.separator;
        try (ZipInputStream zis = new ZipInputStream(new BufferedInputStream(new FileInputStream(zipFile)))) {
            ZipEntry entry;
            byte[] buf = new byte[8192];
            while ((entry = zis.getNextEntry()) != null) {
                String name = entry.getName();
                if (name == null || name.isEmpty() || name.contains("..")) {
                    zis.closeEntry();
                    continue;
                }
                File outFile = new File(destDir, name);
                String canonicalOut = outFile.getCanonicalPath();
                if (!canonicalOut.startsWith(canonicalDest)) {
                    zis.closeEntry();
                    throw new IOException("Blocked Zip-Slip entry: " + name);
                }
                if (entry.isDirectory()) {
                    outFile.mkdirs();
                } else {
                    File parent = outFile.getParentFile();
                    if (parent != null && !parent.exists()) parent.mkdirs();
                    try (FileOutputStream fos = new FileOutputStream(outFile)) {
                        int len;
                        while ((len = zis.read(buf)) > 0) {
                            fos.write(buf, 0, len);
                        }
                    }
                }
                zis.closeEntry();
            }
        }
    }
}

package com.timecard.tracker;

import android.content.Context;
import android.content.SharedPreferences;

/**
 * Modular Dayforce & Legacy Paycheck sync helper extracted from MainActivity.
 * Centralizes paycheck sync cooldown markers and Dayforce DOM scripts.
 */
final class PaycheckSyncController {

    private static final String PREF_DAYFORCE_HISTORY_SYNCED = "tvc_dayforce_history_synced_v1";
    private static final String PREF_DAYFORCE_LAST_SYNC_MS = "tvc_dayforce_last_sync_ms_v1";
    private static final String PREF_LEGACY_PAYCHECKS_SYNCED = "tvc_legacy_paychecks_synced_v1";
    private static final long DAYFORCE_COOLDOWN_MS = 12L * 3600L * 1000L;

    private PaycheckSyncController() {}

    static boolean isDayforceHistorySynced(Context ctx) {
        return ctx.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE)
                .getBoolean(PREF_DAYFORCE_HISTORY_SYNCED, false);
    }

    static void markDayforceHistorySynced(Context ctx) {
        ctx.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putBoolean(PREF_DAYFORCE_HISTORY_SYNCED, true)
                .putLong(PREF_DAYFORCE_LAST_SYNC_MS, System.currentTimeMillis())
                .apply();
    }

    static boolean isWithinDayforceCooldown(Context ctx) {
        long last = ctx.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE)
                .getLong(PREF_DAYFORCE_LAST_SYNC_MS, 0L);
        return last > 0L && (System.currentTimeMillis() - last) < DAYFORCE_COOLDOWN_MS;
    }

    static boolean isLegacyPaychecksSynced(Context ctx) {
        return ctx.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE)
                .getBoolean(PREF_LEGACY_PAYCHECKS_SYNCED, false);
    }

    static void markLegacyPaychecksSynced(Context ctx) {
        ctx.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putBoolean(PREF_LEGACY_PAYCHECKS_SYNCED, true)
                .apply();
    }

    static void clearPaycheckMarkers(Context ctx) {
        SharedPreferences prefs = ctx.getSharedPreferences(PortalHelper.PREFS_NAME, Context.MODE_PRIVATE);
        prefs.edit()
                .remove(PREF_DAYFORCE_HISTORY_SYNCED)
                .remove(PREF_DAYFORCE_LAST_SYNC_MS)
                .remove(PREF_LEGACY_PAYCHECKS_SYNCED)
                .apply();
    }
}

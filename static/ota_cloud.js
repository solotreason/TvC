/**
 * Encrypted Cloud Vault Sync UI Controller for TvC - Timecard Viewer.
 * Extracted from app.js to keep frontend modules focused and maintainable.
 */
(function () {
  let cloudSyncIsConfigured = false;

  async function refreshCloudSyncUI() {
    const badge = document.getElementById('cloudSyncBadge');
    const androidFields = document.getElementById('cloudSyncAndroidFields');
    const desktopHint = document.getElementById('cloudSyncDesktopHint');
    const urlInput = document.getElementById('cloudSyncUrlInput');
    const tokenInput = document.getElementById('cloudSyncTokenInput');
    const passInput = document.getElementById('cloudSyncPassInput');
    const btnText = document.getElementById('cloudSyncNowBtnText');
    if (!badge) return;

    const isAndroid = typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.getCloudSyncConfigJson === 'function';

    try {
      let cfg = { configured: false, has_token: false, has_passphrase: false };
      if (isAndroid) {
        cfg = JSON.parse(window.AndroidNative.getCloudSyncConfigJson() || '{}');
      } else {
        const res = await fetch('/api/cloud-sync/status');
        if (res.ok) cfg = await res.json();
      }
      cloudSyncIsConfigured = !!cfg.configured;

      if (cloudSyncIsConfigured) {
        badge.textContent = 'Connected';
        badge.className = 'text-[10px] font-semibold px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-700';
      } else {
        badge.textContent = 'Not Configured';
        badge.className = 'text-[10px] font-semibold px-2 py-0.5 rounded-full bg-slate-200 text-slate-600';
      }

      if (isAndroid) {
        if (androidFields) androidFields.classList.toggle('hidden', cloudSyncIsConfigured);
        if (desktopHint) desktopHint.classList.add('hidden');
        if (btnText) btnText.textContent = 'Connect Cloud Vault';
        if (urlInput) urlInput.value = '';
        if (tokenInput) tokenInput.value = '';
        if (passInput) passInput.value = '';
      } else {
        if (androidFields) androidFields.classList.add('hidden');
        if (desktopHint) desktopHint.classList.toggle('hidden', cloudSyncIsConfigured);
      }
    } catch (e) {}
  }

  function initCloudVaultUI(hooks) {
    const onRefreshData = (hooks && hooks.onRefreshData) || (async () => {});
    const escapeHtml = (hooks && hooks.escapeHtml) || ((s) => String(s || ''));

    window.onCloudSyncResult = async function (res) {
      const statusMsg = document.getElementById('cloudSyncStatusMsg');
      const btn = document.getElementById('cloudSyncNowBtn');
      if (btn) btn.disabled = false;
      if (statusMsg) statusMsg.classList.remove('hidden');
      if (!res || !res.success) {
        if (statusMsg) {
          statusMsg.innerHTML = `<span class="text-[#dc3545] font-semibold">${escapeHtml((res && res.error) || 'Cloud Vault sync failed')}</span>`;
        }
        return;
      }
      const up = res.snapshots_uploaded || 0;
      const down = res.snapshots_downloaded || 0;
      if (statusMsg) {
        statusMsg.innerHTML = `<span class="text-[#198754] font-semibold"><i class="fa-solid fa-circle-check mr-1"></i> Synced ${res.weeks || 0} wks, ${res.paychecks || 0} paychecks (+${up}/-${down} PDFs)</span>`;
      }
      refreshCloudSyncUI();
      try {
        await onRefreshData();
      } catch (e) {}
    };

    const cloudSyncNowBtn = document.getElementById('cloudSyncNowBtn');
    if (cloudSyncNowBtn) {
      cloudSyncNowBtn.addEventListener('click', async () => {
        const statusMsg = document.getElementById('cloudSyncStatusMsg');
        const isAndroid = typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.runCloudVaultSyncNow === 'function';
        cloudSyncNowBtn.disabled = true;
        if (statusMsg) statusMsg.classList.remove('hidden');

        if (isAndroid) {
          if (!cloudSyncIsConfigured) {
            const urlVal = (document.getElementById('cloudSyncUrlInput')?.value || '').trim();
            const tokenVal = (document.getElementById('cloudSyncTokenInput')?.value || '').trim();
            const passVal = (document.getElementById('cloudSyncPassInput')?.value || '').trim();
            try {
              const saveRes = JSON.parse(window.AndroidNative.saveCloudSyncConfig(urlVal, tokenVal, passVal) || '{}');
              if (!saveRes.success) {
                cloudSyncNowBtn.disabled = false;
                if (statusMsg) statusMsg.innerHTML = `<span class="text-[#dc3545] font-semibold">${escapeHtml(saveRes.error || 'Invalid settings')}</span>`;
                return;
              }
            } catch (e) {
              cloudSyncNowBtn.disabled = false;
              if (statusMsg) statusMsg.innerHTML = '<span class="text-[#dc3545] font-semibold">Failed to save Cloud Vault settings.</span>';
              return;
            }
          }
          try {
            if (statusMsg) statusMsg.innerHTML = '<span class="text-[#0d6efd] font-semibold"><i class="fa-solid fa-circle-notch fa-spin mr-1"></i> Encrypting &amp; syncing...</span>';
            window.AndroidNative.runCloudVaultSyncNow();
          } catch (e) {
            cloudSyncNowBtn.disabled = false;
            if (statusMsg) statusMsg.innerHTML = '<span class="text-[#dc3545] font-semibold">Failed to trigger Android cloud sync.</span>';
          }
        } else {
          if (statusMsg) statusMsg.innerHTML = '<span class="text-[#0d6efd] font-semibold"><i class="fa-solid fa-circle-notch fa-spin mr-1"></i> Encrypting &amp; syncing...</span>';
          try {
            const res = await fetch('/api/cloud-sync/run', { method: 'POST' });
            const data = await res.json();
            await window.onCloudSyncResult(data);
          } catch (e) {
            await window.onCloudSyncResult({ success: false, error: 'Could not reach local server.' });
          }
        }
      });
    }

    const versionBadgeEl = document.getElementById('appVersionBadge');
    if (versionBadgeEl) {
      versionBadgeEl.addEventListener('click', () => refreshCloudSyncUI());
    }
  }

  window.TvcCloudUI = { refresh: refreshCloudSyncUI, init: initCloudVaultUI };
})();

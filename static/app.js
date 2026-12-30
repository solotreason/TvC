// Time Card & Time Off Viewer UI Logic

let currentWeekData = null;
let archivedWeeksList = [];
let activeWeeksList = [];
let allAuditLogs = [];
let allCorrectionsList = [];
let allPaychecksList = [];
let hasLoadedArchiveWeeks = false;
let hasLoadedPaychecks = false;
let latestNotifiedTarget = null;

async function fetchJsonWithTimeout(url, options = {}, timeoutMs = 12000) {
  if (typeof AbortController === 'undefined') {
    const res = await fetch(url, options);
    return res.json();
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, Object.assign({}, options, { signal: controller.signal }));
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}
let pollStatusInterval = null;
let isCheckingSyncStatus = false;
let syncPollStartedAt = 0;
let isSilentSync = false;
let lastSmartCheckAt = 0;
let smartCheckTimer = null;
let isHandlingForegroundResume = false;
let lastForegroundResumeAt = 0;
const SMART_CHECK_INTERVAL_MS = 10 * 60 * 1000; // 10 minutes
const SMART_RESUME_MIN_GAP_MS = 5 * 60 * 1000; // 5 minutes on app resume
const expandedRows = new Set(); // Stores dates of expanded activeRows (starts empty so no day is forced open)

function getLocalIsoDate(offsetDays = 0) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

function isExcludedAlertShift(s) {
  if (!s) return false;
  const raw = String(s.pay_code || '').trim().toUpperCase();
  if (raw.includes('VACATION - EMPLOYEE PREPAID') || (raw.includes('VACATION') && raw.includes('PREPAID'))) {
    return true;
  }
  if (Array.isArray(s.details)) {
    for (const det of s.details) {
      const t = `${(det && det.trans_type) || ''} ${(det && det.activity) || ''}`.trim().toUpperCase();
      if (t.includes('VACATION - EMPLOYEE PREPAID') || (t.includes('VACATION') && t.includes('PREPAID'))) {
        return true;
      }
    }
  }
  return false;
}

function isOptionDayShift(s) {
  if (!s || isExcludedAlertShift(s)) return false;
  if (s.is_option_day) return true;
  const raw = String(s.pay_code || '').trim().toUpperCase();
  if (
    raw.includes('OPTION') ||
    raw.includes('OPT DAY') ||
    raw.includes('OPTDAY') ||
    raw.includes('OPT WK') ||
    raw.includes('OPT WEEK') ||
    raw === 'OPT' ||
    raw === 'OPW' ||
    raw.startsWith('OPT ')
  ) {
    return true;
  }
  if (Array.isArray(s.details)) {
    for (const det of s.details) {
      const t = `${(det && det.trans_type) || ''} ${(det && det.activity) || ''}`.trim().toUpperCase();
      if (
        t.includes('OPTION') ||
        t.includes('OPT DAY') ||
        t.includes('OPTDAY') ||
        t.includes('OPT WK') ||
        t.includes('OPT WEEK') ||
        t === 'OPT' ||
        t === 'OPW'
      ) {
        return true;
      }
    }
  }
  return false;
}

function isCompletedWorkedShift(s) {
  if (!s || isExcludedAlertShift(s)) return false;
  const hasStart = (s.start_time_dec !== null && s.start_time_dec !== undefined) || !!s.start_time_clock;
  const hasEnd = (s.end_time_dec !== null && s.end_time_dec !== undefined) || !!s.end_time_clock;
  return hasStart && hasEnd && (Number(s.total_hours) || 0) > 0.005;
}

function isWaitingForDailyTimecard() {
  if (!isUserLoggedIn) return false;

  const todayIso = getLocalIsoDate(0);
  // Check the latest week in cache or currentWeekData
  let latestWeek = currentWeekData;
  if (weekDetailsCache.size > 0) {
    const sortedDates = Array.from(weekDetailsCache.keys()).sort((a, b) => b.localeCompare(a));
    if (sortedDates.length > 0) {
      latestWeek = weekDetailsCache.get(sortedDates[0]) || currentWeekData;
    }
  }

  if (!latestWeek || !Array.isArray(latestWeek.shifts) || latestWeek.shifts.length === 0) {
    return true;
  }

  const todayShift = latestWeek.shifts.find(s => s.date === todayIso);
  const rawPayCode = todayShift ? String(todayShift.pay_code || '').trim().toUpperCase() : '';
  const todayComplete = !!(
    todayShift && (
      isCompletedWorkedShift(todayShift) ||
      isOptionDayShift(todayShift) ||
      isExcludedAlertShift(todayShift) ||
      rawPayCode.includes('SCHEDULED OFF')
    )
  );

  return !todayComplete;
}

function getInitialSmartCheckTimestamp() {
  try {
    if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.getStoreLastModified === 'function') {
      const mtime = Number(window.AndroidNative.getStoreLastModified()) || 0;
      if (mtime > 0) return mtime;
    }
  } catch (e) { }
  return 0;
}

function refreshBatteryOptimizationNotice() {
  const banner = document.getElementById('batteryOptNotice');
  if (!banner) return;
  try {
    const dismissed = localStorage.getItem('tvc_battery_tip_dismissed') === '1';
    const canCheck = typeof window.AndroidNative !== 'undefined'
      && typeof window.AndroidNative.isIgnoringBatteryOptimizations === 'function';
    if (dismissed || !canCheck || !isUserLoggedIn) {
      banner.classList.add('hidden');
      return;
    }
    if (window.AndroidNative.isIgnoringBatteryOptimizations()) {
      banner.classList.add('hidden');
    } else {
      banner.classList.remove('hidden');
    }
  } catch (e) {
    banner.classList.add('hidden');
  }
}

window.refreshDashboardFromStore = async function (suppressAlreadyNotified = false) {
  weekDetailsCache.clear();
  await checkAuthStatus();
  await Promise.all([
    loadWeeks(currentWeekData ? currentWeekData.week_end_date : null, suppressAlreadyNotified),
    loadTimeOff(),
    loadAuditHistory(suppressAlreadyNotified),
    loadPaychecks()
  ]);
  refreshBatteryOptimizationNotice();
};

function absorbBackgroundNotifiedStateFromStore() {
  try {
    if (!window.TimecardBridge || typeof window.TimecardBridge.getStoreSnapshot !== 'function') return;
    const snap = window.TimecardBridge.getStoreSnapshot();
    if (!snap || typeof snap !== 'object') return;
    const weekDetails = snap.week_details || {};
    Object.keys(weekDetails).forEach(wed => {
      const w = weekDetails[wed];
      const shifts = (w && Array.isArray(w.shifts)) ? w.shifts : [];
      const activeShifts = shifts.filter(s => isCompletedWorkedShift(s) || isOptionDayShift(s));
      knownWorkedDaysByWeek.set(wed, new Set(activeShifts.map(s => s.date)));
      activeShifts.forEach(s => {
        if (s && s.date) notifiedShiftDates.add(s.date);
      });
    });
    if (Array.isArray(snap.audit_logs)) {
      snap.audit_logs.forEach(a => {
        if (a && a.date && a.field_name) {
          const sig = `${a.week_end_date || ''}|${a.date}|${a.field_name}|${a.old_value || ''}|${a.new_value || ''}`;
          notifiedAuditSignatures.add(sig);
        }
      });
    }
  } catch (e) { }
}

async function syncFromNativeDiskIfUpdated() {
  try {
    if (window.TimecardBridge && typeof window.TimecardBridge.reloadFromDiskIfUpdated === 'function') {
      if (window.TimecardBridge.reloadFromDiskIfUpdated()) {
        absorbBackgroundNotifiedStateFromStore();
        lastSmartCheckAt = Math.max(lastSmartCheckAt, getInitialSmartCheckTimestamp() || Date.now());
        await window.refreshDashboardFromStore(true);
        return true;
      }
    }
  } catch (e) { }
  return false;
}

async function runSmartAutoCheckIfNeeded(minGapMs = SMART_CHECK_INTERVAL_MS) {
  await syncFromNativeDiskIfUpdated();
  const diskStamp = getInitialSmartCheckTimestamp();
  if (diskStamp > lastSmartCheckAt) {
    lastSmartCheckAt = diskStamp;
  }
  if (!isUserLoggedIn || pollStatusInterval !== null) return;
  if (!isWaitingForDailyTimecard()) return;
  const now = Date.now();
  if (now - lastSmartCheckAt < minGapMs) return;
  lastSmartCheckAt = now;
  // Silent 1-week background check (no progress bar popup)
  triggerSync(true, 1, false, true);
}

async function handleAppForegroundResume() {
  const now = Date.now();
  if (isHandlingForegroundResume || (now - lastForegroundResumeAt) < 1500) return;
  isHandlingForegroundResume = true;
  lastForegroundResumeAt = now;
  try {
    await syncFromNativeDiskIfUpdated();
    refreshBatteryOptimizationNotice();
    await runSmartAutoCheckIfNeeded(SMART_RESUME_MIN_GAP_MS);
  } finally {
    isHandlingForegroundResume = false;
  }
}

function setupSmartAutoCheck() {
  lastSmartCheckAt = getInitialSmartCheckTimestamp();
  if (smartCheckTimer) clearInterval(smartCheckTimer);
  smartCheckTimer = setInterval(() => {
    runSmartAutoCheckIfNeeded(SMART_CHECK_INTERVAL_MS - 5000);
  }, 60 * 1000); // Lightweight 60s tick that checks elapsed time & sleep condition

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      handleAppForegroundResume();
    }
  });

  window.onAppResumedSmartCheck = function () {
    handleAppForegroundResume();
  };
}

const CURRENCY_FORMATTER = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const MONTH_FORMATTER = new Intl.DateTimeFormat('en-US', { month: 'long', year: 'numeric' });

// Format currency
function formatCurrency(amount) {
  if (amount === undefined || amount === null || isNaN(amount)) return "$0.00";
  return CURRENCY_FORMATTER.format(amount);
}

// Format decimal hours to 2 decimals
function formatDecimal(val) {
  if (val === undefined || val === null || isNaN(val)) return "0.00";
  return Number(val).toFixed(2);
}

// Format minutes diff for punch alterations
function formatDiffMinutes(mins, fieldName) {
  if (fieldName === 'Pay Code') return 'Changed';
  if (mins === 0 || mins === undefined || mins === null) return "—";
  const abs = Math.abs(mins);
  if (fieldName === 'Meal/Unpaid') {
    return mins > 0 ? `+${abs}m added` : `-${abs}m reduced`;
  }
  return mins > 0 ? `+${abs}m later` : `-${abs}m earlier`;
}

function isValidIsoYearDate(dateStr) {
  if (!dateStr) return false;
  const m = String(dateStr).trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
  return !!(m && parseInt(m[1], 10) >= 2000);
}

// Format Date string "Mon 11/02/2026" (auto-repairs legacy 1969/1970 epoch-zero dates using weekEndDate + dayName)
function formatShiftDate(dateStr, dayName, weekEndDate = null) {
  let clean = String(dateStr || '').trim();
  if (!isValidIsoYearDate(clean) && isValidIsoYearDate(weekEndDate) && dayName) {
    const dayMap = { sun: 0, mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6 };
    const targetDow = dayMap[String(dayName).trim().toLowerCase().slice(0, 3)];
    if (targetDow !== undefined) {
      const wp = String(weekEndDate).split('-').map(Number);
      const dt = new Date(Date.UTC(wp[0], wp[1] - 1, wp[2]));
      const delta = (dt.getUTCDay() - targetDow + 7) % 7;
      dt.setUTCDate(dt.getUTCDate() - delta);
      clean = `${dt.getUTCFullYear()}-${String(dt.getUTCMonth() + 1).padStart(2, '0')}-${String(dt.getUTCDate()).padStart(2, '0')}`;
    }
  }
  if (!clean) return '';
  const parts = clean.split('-');
  if (parts.length === 3 && parseInt(parts[0], 10) >= 2000) {
    const shortDay = dayName ? dayName.slice(0, 3) : '';
    return `${shortDay} ${parts[1]}/${parts[2]}/${parts[0]}`.trim();
  }
  return dayName ? dayName.slice(0, 3) : clean;
}

// Format YYYY-MM to "September 2026"
function formatArchiveMonthLabel(yyyyMm) {
  if (!yyyyMm || !yyyyMm.includes('-')) return yyyyMm || '';
  const [y, m] = yyyyMm.split('-').map(Number);
  if (!y || !m || y < 2000) return yyyyMm;
  return MONTH_FORMATTER.format(new Date(y, m - 1, 1));
}

function buildUnifiedArchiveEntries() {
  const knownWeeksByDate = new Map();
  (archivedWeeksList || []).forEach(w => {
    if (w && isValidIsoYearDate(w.week_end_date)) knownWeeksByDate.set(w.week_end_date, w);
  });
  (activeWeeksList || []).forEach(w => {
    if (w && isValidIsoYearDate(w.week_end_date) && !knownWeeksByDate.has(w.week_end_date)) {
      knownWeeksByDate.set(w.week_end_date, w);
    }
  });

  const entries = [];
  const usedWeekDates = new Set();

  // Deduplicate paychecks by statement_id and collapse synthetic DF-* fallback IDs when a real numeric ID exists
  const dedupById = new Map();
  (allPaychecksList || []).forEach(p => {
    if (!p || !isValidIsoYearDate(p.pay_date)) return;
    const sid = String(p.statement_id || `${p.pay_date}|${p.check_type || 'Normal'}|${Number(p.net_pay || 0).toFixed(2)}`);
    if (!dedupById.has(sid)) dedupById.set(sid, p);
  });
  const dedupByFp = new Map();
  Array.from(dedupById.values()).forEach(p => {
    const fp = `${p.pay_date}|${String(p.check_type || 'Normal').toLowerCase()}|${Number(p.net_pay || 0).toFixed(2)}`;
    const isSynthetic = String(p.statement_id || '').startsWith('DF-');
    if (!dedupByFp.has(fp)) {
      dedupByFp.set(fp, p);
    } else {
      const prev = dedupByFp.get(fp);
      const prevSynthetic = String(prev.statement_id || '').startsWith('DF-');
      if (prevSynthetic && !isSynthetic) {
        dedupByFp.set(fp, p);
      } else if (!prevSynthetic && isSynthetic) {
        // Keep real numeric statement ID
      } else {
        dedupByFp.set(`${fp}|${p.statement_id}`, p);
      }
    }
  });

  // 1. Add all synced paychecks (linking matched timecard week at most once per week_end_date to avoid double-counting hours)
  Array.from(dedupByFp.values()).forEach(p => {
    const canAttachWeek = p.matched_week_end
      && knownWeeksByDate.has(p.matched_week_end)
      && !usedWeekDates.has(p.matched_week_end);
    const matchedWeek = canAttachWeek ? knownWeeksByDate.get(p.matched_week_end) : null;
    if (matchedWeek) {
      usedWeekDates.add(matchedWeek.week_end_date);
    }
    const sortDate = matchedWeek ? matchedWeek.week_end_date : p.pay_date;
    entries.push({
      sortDate,
      monthKey: sortDate.slice(0, 7),
      week: matchedWeek,
      paycheck: p
    });
  });

  // 2. Add remaining archived timecard weeks that don't have a linked paycheck yet
  (archivedWeeksList || []).forEach(w => {
    if (!w || !isValidIsoYearDate(w.week_end_date) || usedWeekDates.has(w.week_end_date)) return;
    entries.push({
      sortDate: w.week_end_date,
      monthKey: w.week_end_date.slice(0, 7),
      week: w,
      paycheck: null
    });
  });

  entries.sort((a, b) => b.sortDate.localeCompare(a.sortDate));
  return entries;
}

// Render Unified Monthly Historical Archive (Timecard Weeks + Dayforce Paychecks) separated by Year -> Month
function renderArchiveSection(preferredMonth = null, preferredYear = null) {
  const badge = document.getElementById('archiveBadge');
  const yearSelect = document.getElementById('archiveYearSelect');
  const monthSelect = document.getElementById('archiveMonthSelect');
  const tbody = document.getElementById('archiveTableBody');
  const monthLabelEl = document.getElementById('archiveMonthLabel');
  const countEl = document.getElementById('archiveMonthWeeksCount');
  const hoursEl = document.getElementById('archiveMonthHours');
  const payEl = document.getElementById('archiveMonthGrossPay');
  const netEl = document.getElementById('archiveMonthNetPay');

  const allEntries = buildUnifiedArchiveEntries();

  if (badge) {
    const readyForExactBadge = (hasLoadedArchiveWeeks && hasLoadedPaychecks) || (hasLoadedPaychecks && allEntries.length > 0);
    if (readyForExactBadge) {
      if (allEntries.length > 0) {
        badge.textContent = String(allEntries.length);
        badge.classList.remove('hidden');
      } else {
        badge.textContent = '0';
        badge.classList.add('hidden');
      }
    }
  }

  if (!monthSelect || !tbody) return;

  if (allEntries.length === 0) {
    if (yearSelect) yearSelect.innerHTML = '<option value="">No years</option>';
    monthSelect.innerHTML = '<option value="">No archived months</option>';
    if (monthLabelEl) monthLabelEl.textContent = 'No archived weeks or paychecks yet';
    if (countEl) countEl.textContent = '0';
    if (hoursEl) hoursEl.textContent = '0.00';
    if (payEl) payEl.textContent = '$0.00';
    if (netEl) netEl.textContent = '$0.00';
    tbody.innerHTML = '<tr><td colspan="5" class="p-6 text-center text-[#6c757d]">No archived weeks or paychecks yet. Tap <b>Sync</b> to load your current &amp; past weeks and Dayforce paychecks.</td></tr>';
    return;
  }

  // Extract unique YYYY years in descending chronological order
  const yearsMap = new Map();
  allEntries.forEach(entry => {
    const yr = entry.sortDate.slice(0, 4);
    if (!yr) return;
    if (!yearsMap.has(yr)) yearsMap.set(yr, []);
    yearsMap.get(yr).push(entry);
  });

  const sortedYears = Array.from(yearsMap.keys()).sort((a, b) => b.localeCompare(a));
  const selectedYear = preferredYear && yearsMap.has(preferredYear)
    ? preferredYear
    : (preferredMonth && yearsMap.has(preferredMonth.slice(0, 4))
      ? preferredMonth.slice(0, 4)
      : (yearSelect && yearsMap.has(yearSelect.value) ? yearSelect.value : sortedYears[0]));

  if (yearSelect) {
    yearSelect.innerHTML = '';
    sortedYears.forEach(yr => {
      const opt = document.createElement('option');
      opt.value = yr;
      opt.textContent = `${yr} (${yearsMap.get(yr).length})`;
      yearSelect.appendChild(opt);
    });
    yearSelect.value = selectedYear;
  }

  const entriesInYear = yearsMap.get(selectedYear) || [];
  const monthsMap = new Map();
  entriesInYear.forEach(entry => {
    const ym = entry.monthKey;
    if (!ym) return;
    if (!monthsMap.has(ym)) monthsMap.set(ym, []);
    monthsMap.get(ym).push(entry);
  });

  const sortedMonths = Array.from(monthsMap.keys()).sort((a, b) => b.localeCompare(a));
  const allYearVal = `ALL_${selectedYear}`;
  const currentSelected = preferredMonth && (monthsMap.has(preferredMonth) || preferredMonth === allYearVal)
    ? preferredMonth
    : ((monthsMap.has(monthSelect.value) || monthSelect.value === allYearVal) ? monthSelect.value : sortedMonths[0]);

  monthSelect.innerHTML = '';
  const allOpt = document.createElement('option');
  allOpt.value = allYearVal;
  allOpt.textContent = `All ${selectedYear} (${entriesInYear.length} ${entriesInYear.length === 1 ? 'entry' : 'entries'})`;
  monthSelect.appendChild(allOpt);

  sortedMonths.forEach(ym => {
    const opt = document.createElement('option');
    opt.value = ym;
    const count = monthsMap.get(ym).length;
    opt.textContent = `${formatArchiveMonthLabel(ym)} (${count} ${count === 1 ? 'entry' : 'entries'})`;
    monthSelect.appendChild(opt);
  });

  monthSelect.value = currentSelected;
  renderArchivedWeeksForMonth(currentSelected, allEntries);
}

function renderArchivedWeeksForMonth(yyyyMmOrAllYear, prebuiltEntries = null) {
  const tbody = document.getElementById('archiveTableBody');
  const monthLabelEl = document.getElementById('archiveMonthLabel');
  const countEl = document.getElementById('archiveMonthWeeksCount');
  const hoursEl = document.getElementById('archiveMonthHours');
  const payEl = document.getElementById('archiveMonthGrossPay');
  const netEl = document.getElementById('archiveMonthNetPay');
  if (!tbody) return;

  const isAllYear = String(yyyyMmOrAllYear || '').startsWith('ALL_');
  const targetYear = isAllYear ? String(yyyyMmOrAllYear).slice(4) : '';
  const sourceEntries = Array.isArray(prebuiltEntries) ? prebuiltEntries : buildUnifiedArchiveEntries();
  const entriesInMonth = sourceEntries.filter(e =>
    isAllYear ? e.sortDate.startsWith(targetYear) : e.monthKey === yyyyMmOrAllYear
  );
  if (entriesInMonth.length === 0) {
    tbody.innerHTML = '<tr><td colspan="5" class="p-6 text-center text-[#6c757d]">No archived records for this period.</td></tr>';
    return;
  }

  const safeWeeklyHours = (val) => {
    const n = Number(val);
    return (Number.isFinite(n) && n > 0 && n <= 200) ? n : 0;
  };
  const getEntryHours = (e) => {
    const wkHrs = e.week ? safeWeeklyHours(e.week.total_hours) : 0;
    if (wkHrs > 0) return wkHrs;
    return e.paycheck ? safeWeeklyHours(e.paycheck.total_hours) : 0;
  };
  const totalHours = entriesInMonth.reduce((sum, e) => sum + getEntryHours(e), 0);
  const totalGross = entriesInMonth.reduce((sum, e) => {
    const g = (e.paycheck && Number(e.paycheck.gross_pay) > 0)
      ? Number(e.paycheck.gross_pay)
      : Number((e.week && e.week.gross_pay) || 0);
    return sum + g;
  }, 0);
  const totalNet = entriesInMonth.reduce((sum, e) => sum + Number((e.paycheck && e.paycheck.net_pay) || 0), 0);

  if (monthLabelEl) {
    monthLabelEl.textContent = isAllYear
      ? `${targetYear} Full Year Archive`
      : `${formatArchiveMonthLabel(yyyyMmOrAllYear)} Archive`;
  }
  if (countEl) countEl.textContent = String(entriesInMonth.length);
  if (hoursEl) hoursEl.textContent = formatDecimal(totalHours);
  if (payEl) payEl.textContent = formatCurrency(totalGross);
  if (netEl) netEl.textContent = formatCurrency(totalNet);

  tbody.innerHTML = '';
  entriesInMonth.forEach(entry => {
    const w = entry.week;
    const p = entry.paycheck;
    const tr = document.createElement('tr');
    tr.className = 'hover:bg-[#f8f9fa] transition-colors';

    const primaryDate = w
      ? `Week ${escapePaycheckHtml(w.week_end_date)}`
      : `Pay ${escapePaycheckHtml(formatPaycheckDate(p.pay_date))}`;
    const subDate = (w && p)
      ? `<div class="text-[10px] text-[#6c757d] font-normal">Paid ${escapePaycheckHtml(formatPaycheckDate(p.pay_date))}</div>`
      : (p && p.pay_period ? `<div class="text-[10px] text-[#6c757d] font-normal">${escapePaycheckHtml(p.pay_period)}</div>` : '');

    let statusBadge = `<span class="px-2 py-0.5 rounded bg-[#e9ecef] text-[#495057] text-[10px] font-semibold">${escapePaycheckHtml((w && w.status) || (p && p.check_type) || 'Archived')}</span>`;
    if (p && p.reconcile_status === 'matched') {
      statusBadge += ` <span class="px-1.5 py-0.5 rounded bg-[#d1e7dd] text-[#0f5132] text-[10px] font-bold">Matched</span>`;
    } else if (p && p.reconcile_status === 'discrepancy') {
      const sign = (p.gross_diff || 0) >= 0 ? '+' : '';
      statusBadge += ` <span class="px-1.5 py-0.5 rounded bg-[#f8d7da] text-[#842029] text-[10px] font-bold">Diff ${sign}${formatCurrency(p.gross_diff)}</span>`;
    }

    const hrsVal = getEntryHours(entry);
    const hrsDisplay = hrsVal > 0 ? `${formatDecimal(hrsVal)}h` : '<span class="text-[#adb5bd]">—</span>';

    const grossVal = (p && Number(p.gross_pay) > 0) ? Number(p.gross_pay) : Number((w && w.gross_pay) || 0);
    const netVal = p ? Number(p.net_pay || 0) : 0;
    let payHtml = '';
    if (grossVal > 0 && netVal > 0) {
      payHtml = `<div class="font-mono font-bold text-[#0f766e]">${formatCurrency(netVal)} <span class="text-[10px] font-normal text-[#6c757d]">net</span></div>
                 <div class="font-mono text-[10px] text-[#495057]">${formatCurrency(grossVal)} gross</div>`;
    } else if (netVal > 0) {
      payHtml = `<div class="font-mono font-bold text-[#0f766e]">${formatCurrency(netVal)} <span class="text-[10px] font-normal text-[#6c757d]">net</span></div>`;
    } else {
      payHtml = `<div class="font-mono font-bold text-[#198754]">${formatCurrency(grossVal)}</div>`;
    }

    const viewWeekBtnHtml = w
      ? `<button type="button" class="view-archived-week-btn w-full sm:w-auto sm:min-w-[102px] inline-flex items-center justify-center gap-1 px-2.5 py-1.5 rounded bg-[#1e293b] hover:bg-[#0f172a] text-white text-[11px] font-bold cursor-pointer transition-colors whitespace-nowrap shadow-xs">
           <i class="fa-regular fa-eye text-[10px]"></i><span>View Week</span>
         </button>`
      : `<span title="Timecard punch details are not available for weeks prior to app sync"
           class="w-full sm:w-auto sm:min-w-[102px] inline-flex items-center justify-center px-2.5 py-1.5 rounded bg-[#f1f3f5] text-[#adb5bd] border border-[#e9ecef] text-[11px] font-semibold whitespace-nowrap">
           Unavailable
         </span>`;

    const hasSnapshot = !!(p && p.details && (p.details.has_snapshot === true || (typeof p.details.statement_image === 'string' && p.details.statement_image.startsWith('data:image/'))));
    const viewPaycheckBtnHtml = p
      ? `<button type="button" class="view-archived-paycheck-btn w-full sm:w-auto sm:min-w-[116px] inline-flex items-center justify-center gap-1 px-2.5 py-1.5 rounded bg-[#0f766e] hover:bg-[#115e59] text-white text-[11px] font-bold cursor-pointer transition-colors whitespace-nowrap shadow-xs">
           <i class="fa-solid ${hasSnapshot ? 'fa-file-pdf' : 'fa-money-check-dollar'} text-[10px]"></i><span>${hasSnapshot ? 'View Snapshot' : 'View Paycheck'}</span>
         </button>`
      : `<span class="w-full sm:w-auto sm:min-w-[116px] inline-flex items-center justify-center px-2.5 py-1.5 rounded bg-[#f8f9fa] text-[#adb5bd] border border-[#e9ecef] text-[11px] font-medium whitespace-nowrap">
           No Paycheck
         </span>`;

    tr.innerHTML = `
      <td class="font-bold text-[#1e293b] align-middle whitespace-nowrap">${primaryDate}${subDate}</td>
      <td class="hidden sm:table-cell align-middle">${statusBadge}</td>
      <td class="text-right hidden sm:table-cell align-middle font-mono font-semibold text-[#212529] whitespace-nowrap">${hrsDisplay}</td>
      <td class="text-right align-middle whitespace-nowrap">${payHtml}</td>
      <td class="text-right align-middle w-[124px] sm:w-auto">
        <div class="flex flex-col sm:flex-row items-stretch sm:items-center justify-end gap-1.5">
          ${viewWeekBtnHtml}
          ${viewPaycheckBtnHtml}
        </div>
      </td>
    `;

    const wkBtn = tr.querySelector('.view-archived-week-btn');
    if (wkBtn && w) {
      wkBtn.addEventListener('click', () => {
        openArchivedWeekInViewer(w.week_end_date, w.status || 'Archived');
      });
    }
    const pcBtn = tr.querySelector('.view-archived-paycheck-btn');
    if (pcBtn && p) {
      pcBtn.addEventListener('click', () => {
        openPaycheckModal(p, w);
      });
    }
    tbody.appendChild(tr);
  });
}

async function openPaycheckModal(p, linkedWeek = null) {
  const modal = document.getElementById('paycheckModal');
  const titleEl = document.getElementById('paycheckModalTitle');
  const bodyEl = document.getElementById('paycheckModalBody');
  if (!modal || !bodyEl || !p) return;

  if (titleEl) {
    titleEl.textContent = `Paycheck • ${formatPaycheckDate(p.pay_date)} (${p.check_type || 'Normal'})`;
  }

  const det = (p.details && typeof p.details === 'object') ? p.details : {};
  let rawStatementImg = (typeof det.statement_image === 'string') ? det.statement_image : '';
  if (!rawStatementImg && det.has_snapshot === true && p.statement_id) {
    try {
      const snapRes = await fetch(`/api/paychecks/${encodeURIComponent(p.statement_id)}/snapshot`);
      if (snapRes && snapRes.ok) {
        const snapData = await snapRes.json();
        if (snapData && typeof snapData.statement_image === 'string') {
          rawStatementImg = snapData.statement_image;
        }
      }
    } catch (eSnap) { }
  }
  const statementImg = (typeof rawStatementImg === 'string' && /^data:image\/(jpeg|jpg|png|webp);base64,[A-Za-z0-9+/=]+$/i.test(rawStatementImg))
    ? rawStatementImg
    : '';
  const statementText = (typeof det.statement_text === 'string' && det.statement_text.trim().length > 0)
    ? det.statement_text
    : '';

  const snapDiagNote = det.snapshot_diag ? ` (${escapePaycheckHtml(det.snapshot_diag)})` : '';
  let mainStatementHtml = '';
  if (statementImg) {
    mainStatementHtml = `
      <div class="space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] font-bold text-[#1e293b]">
          <span><i class="fa-solid fa-file-pdf text-[#dc3545] mr-1"></i>Official Paycheck Statement</span>
          <div class="flex items-center gap-1.5">
            <span class="text-[10px] font-normal text-[#6c757d] hidden sm:inline">Pinch or tap image to zoom</span>
            <button type="button" id="stmtZoomOutBtn" class="px-2 py-0.5 rounded border border-[#ced4da] bg-white hover:bg-[#f1f5f9] text-[#1e293b] text-[11px] font-bold cursor-pointer" title="Zoom Out">−</button>
            <button type="button" id="stmtZoomResetBtn" class="px-2 py-0.5 rounded border border-[#ced4da] bg-[#f8f9fa] hover:bg-[#e9ecef] text-[#1e293b] text-[10px] font-mono font-semibold cursor-pointer" title="Reset Zoom">100%</button>
            <button type="button" id="stmtZoomInBtn" class="px-2 py-0.5 rounded border border-[#ced4da] bg-white hover:bg-[#f1f5f9] text-[#1e293b] text-[11px] font-bold cursor-pointer" title="Zoom In">+</button>
          </div>
        </div>
        <div id="paycheckStatementWrap" class="border border-[#dee2e6] rounded-lg overflow-auto max-h-[75vh] bg-white p-1.5 shadow-inner touch-pan-x touch-pan-y">
          <img id="paycheckStatementImg" src="${statementImg}" alt="Official Paycheck Statement"
            style="width: 100%; max-width: none;"
            class="h-auto block rounded cursor-zoom-in select-none" draggable="false" />
        </div>
      </div>`;
  } else if (statementText) {
    mainStatementHtml = `
      <div class="space-y-1.5">
        <div class="flex items-center justify-between text-[11px] font-bold text-[#1e293b]">
          <span><i class="fa-solid fa-file-lines text-[#0f766e] mr-1"></i>Official Legacy Earnings Statement</span>
          <span class="text-[10px] font-normal text-[#6c757d]">Full statement view</span>
        </div>
        <pre class="font-mono text-[11px] sm:text-xs leading-relaxed bg-[#f8f9fa] text-[#1e293b] border border-[#dee2e6] rounded-lg p-3 sm:p-4 overflow-x-auto max-h-[75vh] whitespace-pre shadow-inner">${escapePaycheckHtml(statementText)}</pre>
      </div>`;
  } else {
    mainStatementHtml = `
      <div class="bg-[#fffbeb] border border-[#fde68a] rounded-lg p-4 text-center space-y-1.5">
        <div class="text-xs font-bold text-[#92400e]"><i class="fa-solid fa-file-pdf mr-1"></i>Statement Snapshot Not Synced Yet</div>
        <div class="text-[11px] text-[#78350f]">Tap <b>Sync</b> to fetch the official PDF paycheck statement for ${escapePaycheckHtml(formatPaycheckDate(p.pay_date))} from Dayforce.${snapDiagNote}</div>
      </div>`;
  }

  const reconcileHtml = p.matched_week_end
    ? `<div class="bg-[#f8f9fa] rounded p-2.5 border border-[#dee2e6] flex flex-wrap items-center justify-between gap-2 text-[11px]">
         <div>
           <div class="font-bold text-[#1e293b]">Timecard vs. Paycheck (${escapePaycheckHtml(p.matched_week_end)})</div>
           <div class="text-[#495057] mt-0.5">
             Timecard Gross: <b>${formatCurrency(p.timecard_gross)}</b> (${formatDecimal(p.timecard_hours)}h)
             ${p.gross_diff !== null && p.gross_diff !== undefined ? ` • <b class="${Math.abs(p.gross_diff) <= 1 ? 'text-[#198754]' : 'text-[#dc3545]'}">Diff: ${p.gross_diff >= 0 ? '+' : ''}${formatCurrency(p.gross_diff)}</b>` : ''}
           </div>
         </div>
         ${linkedWeek ? `<button type="button" id="modalJumpWeekBtn" class="px-2.5 py-1 rounded bg-[#1e293b] hover:bg-[#0f172a] text-white text-[11px] font-bold cursor-pointer">View Week →</button>` : ''}
       </div>`
    : '';

  bodyEl.innerHTML = `
    ${mainStatementHtml}
    ${reconcileHtml}
  `;

  const stmtWrapEl = bodyEl.querySelector('#paycheckStatementWrap');
  const stmtImgEl = bodyEl.querySelector('#paycheckStatementImg');
  const zoomInBtn = bodyEl.querySelector('#stmtZoomInBtn');
  const zoomOutBtn = bodyEl.querySelector('#stmtZoomOutBtn');
  const zoomResetBtn = bodyEl.querySelector('#stmtZoomResetBtn');
  if (stmtImgEl && stmtWrapEl) {
    let zoomScale = 1;
    let pinchStartDist = 0;
    let pinchStartScale = 1;
    let suppressNextClick = false;

    const applyZoom = (nextScale, focalClientX = null, focalClientY = null) => {
      const clamped = Math.max(1, Math.min(4, Math.round(nextScale * 100) / 100));
      const prevScale = zoomScale;
      zoomScale = clamped;
      stmtImgEl.style.width = `${Math.round(clamped * 100)}%`;
      stmtImgEl.classList.toggle('cursor-zoom-in', clamped <= 1.05);
      stmtImgEl.classList.toggle('cursor-zoom-out', clamped > 1.05);
      if (zoomResetBtn) zoomResetBtn.textContent = `${Math.round(clamped * 100)}%`;
      if (focalClientX !== null && focalClientY !== null && prevScale > 0 && clamped !== prevScale) {
        const rect = stmtWrapEl.getBoundingClientRect();
        const relX = (focalClientX - rect.left) + stmtWrapEl.scrollLeft;
        const relY = (focalClientY - rect.top) + stmtWrapEl.scrollTop;
        const ratio = clamped / prevScale;
        stmtWrapEl.scrollLeft = Math.max(0, relX * ratio - (focalClientX - rect.left));
        stmtWrapEl.scrollTop = Math.max(0, relY * ratio - (focalClientY - rect.top));
      }
    };

    stmtImgEl.addEventListener('click', (e) => {
      if (suppressNextClick) {
        suppressNextClick = false;
        return;
      }
      applyZoom(zoomScale > 1.05 ? 1 : 2.1, e.clientX, e.clientY);
    });

    stmtWrapEl.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches.length === 2) {
        const dx = e.touches[0].clientX - e.touches[1].clientX;
        const dy = e.touches[0].clientY - e.touches[1].clientY;
        pinchStartDist = Math.hypot(dx, dy);
        pinchStartScale = zoomScale;
        suppressNextClick = true;
      }
    }, { passive: true });

    stmtWrapEl.addEventListener('touchmove', (e) => {
      if (e.touches && e.touches.length === 2 && pinchStartDist > 0) {
        e.preventDefault();
        const dx = e.touches[0].clientX - e.touches[1].clientX;
        const dy = e.touches[0].clientY - e.touches[1].clientY;
        const dist = Math.hypot(dx, dy);
        const midX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
        const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
        applyZoom(pinchStartScale * (dist / pinchStartDist), midX, midY);
      }
    }, { passive: false });

    stmtWrapEl.addEventListener('touchend', (e) => {
      if (!e.touches || e.touches.length < 2) {
        pinchStartDist = 0;
      }
    }, { passive: true });

    stmtWrapEl.addEventListener('wheel', (e) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        const delta = e.deltaY < 0 ? 0.25 : -0.25;
        applyZoom(zoomScale + delta, e.clientX, e.clientY);
      }
    }, { passive: false });

    if (zoomInBtn) zoomInBtn.addEventListener('click', () => applyZoom(zoomScale + 0.5));
    if (zoomOutBtn) zoomOutBtn.addEventListener('click', () => applyZoom(zoomScale - 0.5));
    if (zoomResetBtn) zoomResetBtn.addEventListener('click', () => applyZoom(1));
  }

  const jumpBtn = bodyEl.querySelector('#modalJumpWeekBtn');
  if (jumpBtn && linkedWeek) {
    jumpBtn.addEventListener('click', () => {
      modal.classList.add('hidden');
      openArchivedWeekInViewer(linkedWeek.week_end_date, linkedWeek.status || 'Archived');
    });
  }

  modal.classList.remove('hidden');
}

async function openArchivedWeekInViewer(weekEndDate, statusLabel = 'Archived') {
  if (!weekEndDate) return;
  const tabTimeCardBtn = document.getElementById('tabTimeCard');
  if (tabTimeCardBtn) tabTimeCardBtn.click();

  const select = document.getElementById('weekSelect');
  if (select) {
    let existingOpt = Array.from(select.options).find(o => o.value === weekEndDate);
    if (!existingOpt) {
      existingOpt = document.createElement('option');
      existingOpt.value = weekEndDate;
      existingOpt.textContent = `${weekEndDate} (${statusLabel} • Archived)`;
      existingOpt.dataset.archivedTemp = 'true';
      select.appendChild(existingOpt);
    }
    select.value = weekEndDate;
  }

  await loadWeekDetails(weekEndDate);
}

// Load all available weeks (capped at 8 active weeks; older weeks in archived_weeks)
async function loadWeeks(preferredWeek = null, suppressNotify = false, fastInitial = false) {
  try {
    const res = await fetch(fastInitial ? '/api/weeks?fast=1' : '/api/weeks');
    const data = await res.json();
    activeWeeksList = (Array.isArray(data.weeks) ? data.weeks : []).filter(w => w && isValidIsoYearDate(w.week_end_date));
    if (!fastInitial || (Array.isArray(data.archived_weeks) && data.archived_weeks.length > 0)) {
      archivedWeeksList = (Array.isArray(data.archived_weeks) ? data.archived_weeks : []).filter(w => w && isValidIsoYearDate(w.week_end_date));
      if (!fastInitial) hasLoadedArchiveWeeks = true;
      renderArchiveSection();
    }

    const select = document.getElementById('weekSelect');
    select.innerHTML = '';

    if (!data.weeks || data.weeks.length === 0) {
      select.innerHTML = '<option value="">No weeks synced</option>';
      currentWeekData = null;
      const grossEl = document.getElementById('kpiGrossPay');
      const hoursEl = document.getElementById('kpiTotalHours');
      const updatedEl = document.getElementById('kpiLastUpdated');
      if (grossEl) grossEl.textContent = '0.00';
      if (hoursEl) hoursEl.textContent = '0.00';
      if (updatedEl) updatedEl.textContent = '--';
      const driverRateEl = document.getElementById('driverRateTop');
      if (driverRateEl) driverRateEl.textContent = '—';
      const statusBadge = document.getElementById('weekStatusBadge');
      if (statusBadge) {
        statusBadge.textContent = 'Not Synced';
        statusBadge.className = 'px-2 py-0.5 rounded bg-[#e9ecef] text-[#495057] font-semibold';
      }
      const dotRemainingEl = document.getElementById('kpiDotRemaining');
      if (dotRemainingEl) {
        dotRemainingEl.textContent = '60.00';
        dotRemainingEl.className = 'font-bold text-sm sm:text-base text-[#198754]';
      }
      const tbody = document.getElementById('shiftsTableBody');
      if (tbody) {
        const emptyHint = isUserLoggedIn
          ? 'No timecard data synced yet. Click <b>Sync</b> to load your timecards.'
          : 'No timecard data synced yet. Click <b>Log In</b> to sign in and sync your timecards.';
        tbody.innerHTML = `<tr><td colspan="9" class="p-6 text-center text-[#6c757d]">${emptyHint}</td></tr>`;
      }
      renderAuditHistoryForCurrentWeek();
      updateAuthGateUI(false);
      return;
    }

    data.weeks.forEach(w => {
      const opt = document.createElement('option');
      opt.value = w.week_end_date;
      opt.textContent = `${w.week_end_date} (${w.status})`;
      select.appendChild(opt);
    });

    const targetWeek = preferredWeek || data.weeks[0].week_end_date;
    select.value = targetWeek;
    await loadWeekDetails(targetWeek, true, suppressNotify);
    // Unhide dashboard AFTER shifts table is populated so the table never flashes empty or disappears/reappears
    updateAuthGateUI(true);
  } catch (err) {
    console.error('Failed to load weeks:', err);
    updateAuthGateUI(activeWeeksList.length > 0);
  }
}

async function loadArchivedWeeksDeferred() {
  try {
    const res = await fetch('/api/archive');
    if (!res.ok) return;
    const data = await res.json();
    if (Array.isArray(data.archived_weeks)) {
      archivedWeeksList = data.archived_weeks.filter(w => w && isValidIsoYearDate(w.week_end_date));
    }
  } catch (e) { }
  hasLoadedArchiveWeeks = true;
  renderArchiveSection();
}

// In-Memory Week Details Cache for instant 0ms week toggling
const weekDetailsCache = new Map();
const knownWorkedDaysByWeek = new Map(); // Tracks known active shift dates per week to detect newly posted daily timecards
const notifiedShiftDates = new Set();
const notifiedAuditSignatures = new Set();
const notifiedOptionBankSignatures = new Set();

function requestBrowserNotificationPermission() {
  if (typeof window.AndroidNative !== 'undefined') return;
  try {
    if ('Notification' in window && Notification.permission === 'default') {
      Notification.requestPermission();
    }
  } catch (e) { }
}

function dispatchSystemNotification(title, body, targetWeekEnd = '', targetShiftDate = '') {
  latestNotifiedTarget = { weekEndDate: targetWeekEnd || '', shiftDate: targetShiftDate || '' };

  // 1. Show In-App Notification Banner
  const toast = document.getElementById('newTimecardToast');
  const toastTitle = document.getElementById('newTimecardToastTitle');
  const toastBody = document.getElementById('newTimecardToastBody');
  if (toast && toastTitle && toastBody) {
    toastTitle.textContent = title;
    toastBody.textContent = body;
    toast.classList.remove('hidden');
  }

  // 2. Native Android Status Bar Notification OR Web Browser OS Notification (strictly mutually exclusive)
  if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.showTimecardNotificationForShift === 'function') {
    try {
      window.AndroidNative.showTimecardNotificationForShift(title, body, targetWeekEnd || '', targetShiftDate || '');
    } catch (e) { }
    return;
  }

  try {
    if (typeof window.AndroidNative === 'undefined' && 'Notification' in window && Notification.permission === 'granted') {
      const n = new Notification(title, { body: body });
      n.onclick = () => {
        try { window.focus(); } catch (e) { }
        window.focusShiftFromNotification(targetWeekEnd || '', targetShiftDate || '');
      };
    }
  } catch (e) { }
}

// Deep-Link Handler: Open Time Card Viewer to the target week, expand day, scroll & pulse highlight
window.focusShiftFromNotification = async function (weekEndDate, shiftDate) {
  try {
    await syncFromNativeDiskIfUpdated();

    // Dismiss toast banner if visible
    const toast = document.getElementById('newTimecardToast');
    if (toast) toast.classList.add('hidden');

    if (shiftDate && String(shiftDate).startsWith('opt_')) {
      const tabTimeOffBtn = document.getElementById('tabTimeOff');
      if (tabTimeOffBtn) tabTimeOffBtn.click();
      return;
    }

    // Switch to Time Card Viewer tab
    const tabTimeCardBtn = document.getElementById('tabTimeCard');
    if (tabTimeCardBtn) tabTimeCardBtn.click();

    let targetWeek = weekEndDate || (currentWeekData ? currentWeekData.week_end_date : '');
    if (!targetWeek) {
      const select = document.getElementById('weekSelect');
      if (select && select.value) targetWeek = select.value;
    }

    if (targetWeek) {
      const select = document.getElementById('weekSelect');
      if (select) {
        select.value = targetWeek;
      }
      await loadWeekDetails(targetWeek, true, true);
    }

    if (shiftDate && currentWeekData) {
      expandedRows.add(shiftDate);
      renderWeek(currentWeekData);

      setTimeout(() => {
        const safeSelDate = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(String(shiftDate)) : String(shiftDate).replace(/[^a-zA-Z0-9_-]/g, '');
        const row = document.querySelector(`tr.timecard-card[data-date="${safeSelDate}"]`);
        if (row) {
          row.scrollIntoView({ behavior: 'smooth', block: 'center' });
          row.classList.remove('notification-highlight-pulse');
          void row.offsetWidth; // Force reflow to restart animation
          row.classList.add('notification-highlight-pulse');
          setTimeout(() => {
            row.classList.remove('notification-highlight-pulse');
          }, 3600);
        }
      }, 80);
    }
  } catch (err) {
    console.error('Failed to focus shift from notification:', err);
  }
};

function isHolidayShift(tc) {
  if (!tc || isExcludedAlertShift(tc)) return false;
  // Only UPS Holiday Day Off (non-worked paid holiday with no worked clock-in/out punches)
  const hasWorkedPunches =
    (tc.start_time_dec !== null && tc.start_time_dec !== undefined) ||
    (tc.end_time_dec !== null && tc.end_time_dec !== undefined) ||
    Boolean(tc.start_time_clock && tc.end_time_clock);
  if (hasWorkedPunches) return false;
  if (tc.is_holiday === true) return true;
  const raw = String(tc.pay_code || '').trim().toUpperCase();
  if (raw.includes('HOLIDAY') || raw.includes('HOL PAY') || raw.includes('PAID HOL') || raw.includes('NON-WORKED HOL') || raw === 'HOL' || raw.startsWith('HOL ')) {
    return true;
  }
  if (Array.isArray(tc.details)) {
    for (const d of tc.details) {
      const t = `${(d && d.trans_type) || ''} ${(d && d.activity) || ''}`.trim().toUpperCase();
      if (t.includes('HOLIDAY') || t.includes('HOL PAY') || t.includes('PAID HOL') || t.includes('NON-WORKED HOL') || t === 'HOL' || t.startsWith('HOL ')) {
        return true;
      }
    }
  }
  return false;
}

function notifySyncCycleAlerts({
  newTimecards = [],
  newAudits = [],
  optionDayAlerts = [],
  fallbackWeekEndDate = ''
} = {}) {
  const segments = [];

  // 1. Completed worked shifts, Holiday Pay shifts, or daily Option Day rows
  const freshItems = Array.isArray(newTimecards)
    ? newTimecards.filter(
      tc => tc && tc.date && !isExcludedAlertShift(tc) && !notifiedShiftDates.has(tc.date)
        && (isCompletedWorkedShift(tc) || isOptionDayShift(tc) || (isHolidayShift(tc) && ((tc.total_hours || 0) > 0.005 || (tc.gross_pay || 0) > 0.005)))
    )
    : [];

  if (freshItems.length > 0) {
    freshItems.forEach(tc => notifiedShiftDates.add(tc.date));
    const latestItem = freshItems[freshItems.length - 1];
    const targetWeekEnd = latestItem.week_end_date || fallbackWeekEndDate || (currentWeekData ? currentWeekData.week_end_date : '');
    const targetShiftDate = latestItem.date || '';

    const lines = freshItems.map(tc => {
      const label = formatShiftDate(tc.date, tc.day_name || '');
      const isOpt = isOptionDayShift(tc);
      const isHol = isHolidayShift(tc);
      const punches = isOpt
        ? (tc.pay_code || 'OPTION DAY')
        : (isHol && (!tc.start_time_clock || !tc.end_time_clock))
          ? (tc.pay_code || 'HOLIDAY PAY')
          : `${tc.start_time_clock} – ${tc.end_time_clock}`;
      const hrs = formatDecimal(tc.total_hours || 0);
      const pay = formatCurrency(tc.gross_pay || 0);
      return `${label}: ${punches} (${hrs} hrs • ${pay})`;
    });

    const singleIsOpt = freshItems.length === 1 && isOptionDayShift(freshItems[0]);
    const singleIsHol = freshItems.length === 1 && isHolidayShift(freshItems[0]);
    const title = freshItems.length === 1
      ? (singleIsOpt
        ? `Option Day Used (${formatShiftDate(freshItems[0].date, freshItems[0].day_name || '')})`
        : singleIsHol
          ? `UPS Holiday Day Off (${formatShiftDate(freshItems[0].date, freshItems[0].day_name || '')})`
          : `New Timecard Added (${formatShiftDate(freshItems[0].date, freshItems[0].day_name || '')})`)
      : `${freshItems.length} New Daily Timecards Added`;

    segments.push({
      title,
      body: lines.join(' | '),
      weekEndDate: targetWeekEnd,
      shiftDate: targetShiftDate
    });
  }

  // 2. Option Day / Option Week entitlement bank drops (when not already covered by a daily Option Day row)
  const hasDailyOptAlert = freshItems.some(tc => isOptionDayShift(tc))
    || (Array.isArray(newTimecards) && newTimecards.some(tc => isOptionDayShift(tc)));

  if (Array.isArray(optionDayAlerts) && optionDayAlerts.length > 0) {
    const freshOptDrops = optionDayAlerts.filter(opt => {
      if (!opt || isExcludedAlertShift(opt)) return false;
      const tType = String(opt.timeoff_type || 'OPT').trim().toUpperCase();
      const sig = `${tType}|${formatDecimal(opt.old_available)}->${formatDecimal(opt.new_available)}`;
      if (notifiedOptionBankSignatures.has(sig)) return false;
      notifiedOptionBankSignatures.add(sig);
      return true;
    });

    if (!hasDailyOptAlert && freshOptDrops.length > 0) {
      const optAlert = freshOptDrops[0];
      const optType = String(optAlert.timeoff_type || 'OPT').trim().toUpperCase();
      const optTitle = `${optAlert.title || 'Option Day'} Used`;
      const optBody = `${optAlert.title || 'Option Day'} balance decreased: ${formatDecimal(optAlert.old_available)} → ${formatDecimal(optAlert.new_available)} ${optAlert.time_basis || 'Days'} remaining`;
      segments.push({
        title: optTitle,
        body: optBody,
        weekEndDate: '',
        shiftDate: `opt_${optType}`
      });
    }
  }

  // 3. Supervisor Punch Modifications
  const freshAudits = Array.isArray(newAudits)
    ? newAudits.filter(a => {
      if (!a || !a.date || !a.field_name) return false;
      if (isExcludedAlertShift(a)) return false;
      const sig = `${a.week_end_date || ''}|${a.date}|${a.field_name}|${a.old_value || ''}|${a.new_value || ''}`;
      if (notifiedAuditSignatures.has(sig)) return false;
      notifiedAuditSignatures.add(sig);
      return true;
    })
    : [];

  if (freshAudits.length > 0) {
    const latest = freshAudits[freshAudits.length - 1];
    const targetWeekEnd = latest.week_end_date || fallbackWeekEndDate || (currentWeekData ? currentWeekData.week_end_date : '');
    const targetShiftDate = latest.date || '';
    const title = freshAudits.length === 1
      ? `Punch Modification Detected (${latest.date})`
      : `${freshAudits.length} Punch Modifications Detected`;
    const body = freshAudits
      .map(a => `${a.date} ${a.field_name}: ${a.old_value || ''} → ${a.new_value || ''}`)
      .join(' | ');
    segments.push({
      title,
      body,
      weekEndDate: targetWeekEnd,
      shiftDate: targetShiftDate
    });
  }

  if (segments.length === 0) return false;

  const primary = segments[0];
  if (segments.length === 1) {
    dispatchSystemNotification(primary.title, primary.body, primary.weekEndDate, primary.shiftDate);
    return true;
  }

  const sameDate = !!primary.shiftDate && segments.every(s => s.shiftDate === primary.shiftDate);
  const combinedTitle = sameDate
    ? `Timecard & Punch Update (${primary.shiftDate})`
    : `${primary.title} + ${segments.length - 1} More Update${segments.length > 2 ? 's' : ''}`;
  const combinedBody = segments.map(s => s.body).join(' | ');
  dispatchSystemNotification(combinedTitle, combinedBody, primary.weekEndDate, primary.shiftDate);
  return true;
}

function notifyDailyTimecardAdded(newTimecards, fallbackWeekEndDate = '') {
  return notifySyncCycleAlerts({ newTimecards, fallbackWeekEndDate });
}

function notifyPunchAuditsDetected(newAudits, fallbackWeekEndDate = '') {
  return notifySyncCycleAlerts({ newAudits, fallbackWeekEndDate });
}

let activeWeekFetchController = null;

// Load details for a selected week (Instant 0ms from cache, or fetch with AbortController cancellation)
async function loadWeekDetails(weekEndDate, forceRefresh = false, suppressNotify = false) {
  if (!weekEndDate) return;

  // Cancel any stale in-flight week fetch when user steps rapidly across weeks
  if (activeWeekFetchController) {
    try { activeWeekFetchController.abort(); } catch (e) {}
    activeWeekFetchController = null;
  }

  // Start each week view with all day accordions collapsed by default
  expandedRows.clear();

  // Instant cache hit: render immediately with zero network delay
  if (!forceRefresh && weekDetailsCache.has(weekEndDate)) {
    const cachedData = weekDetailsCache.get(weekEndDate);
    currentWeekData = cachedData;
    renderWeek(cachedData);
    return;
  }

  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  activeWeekFetchController = controller;
  try {
    const fetchOpts = controller ? { signal: controller.signal } : {};
    const res = await fetch(`/api/weeks/${encodeURIComponent(weekEndDate)}`, fetchOpts);
    if (!res.ok) throw new Error('Week not found');
    const data = await res.json();
    if (controller && activeWeekFetchController !== controller) return;

    // Detect if any new completed daily timecard or Option Day appeared in an already-known week
    const activeShifts = (data.shifts || []).filter(
      s => isCompletedWorkedShift(s) || isOptionDayShift(s)
    );
    if (suppressNotify) {
      activeShifts.forEach(s => {
        if (s && s.date) notifiedShiftDates.add(s.date);
      });
    } else if (knownWorkedDaysByWeek.has(weekEndDate)) {
      const prevSet = knownWorkedDaysByWeek.get(weekEndDate);
      const newlyAdded = activeShifts.filter(s => !prevSet.has(s.date));
      if (newlyAdded.length > 0) {
        notifyDailyTimecardAdded(newlyAdded, weekEndDate);
      }
    } else {
      // Initial baseline load for this week: mark existing completed/option-day shifts as already known
      activeShifts.forEach(s => {
        if (s && s.date) notifiedShiftDates.add(s.date);
      });
    }
    knownWorkedDaysByWeek.set(weekEndDate, new Set(activeShifts.map(s => s.date)));

    weekDetailsCache.set(weekEndDate, data);
    currentWeekData = data;
    renderWeek(data);
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    console.error('Failed to load week details:', err);
  } finally {
    if (controller && activeWeekFetchController === controller) {
      activeWeekFetchController = null;
    }
  }
}

// Toggle activeRow expansion for a given shift date
function toggleActiveRow(dateStr) {
  if (expandedRows.has(dateStr)) {
    expandedRows.delete(dateStr);
  } else {
    expandedRows.add(dateStr);
  }
  if (currentWeekData) {
    renderWeek(currentWeekData);
  }
}

// Render weekly view
function renderWeek(data) {
  // 1. Update top summary metrics
  const grossEl = document.getElementById('kpiGrossPay');
  const hoursEl = document.getElementById('kpiTotalHours');
  const updatedEl = document.getElementById('kpiLastUpdated');
  if (grossEl) grossEl.textContent = formatDecimal(data.gross_pay);
  if (hoursEl) hoursEl.textContent = formatDecimal(data.total_hours);
  if (updatedEl) updatedEl.textContent = data.last_updated_source || 'Recently';

  const statusBadge = document.getElementById('weekStatusBadge');
  if (statusBadge) {
    statusBadge.textContent = data.status || 'Pending';
    if (data.status === 'Pending') {
      statusBadge.className = 'px-2 py-0.5 rounded bg-[#fff3cd] text-[#856404] border border-[#ffeeba] font-bold';
    } else {
      statusBadge.className = 'px-2 py-0.5 rounded bg-[#e9ecef] text-[#495057] font-semibold';
    }
  }

  // Find Base Rate
  let maxRate = 0.0;
  for (const s of (data.shifts || [])) {
    if (s.pay_rate > maxRate) maxRate = s.pay_rate;
    for (const d of (s.details || [])) {
      if (d.rate > maxRate) maxRate = d.rate;
    }
  }
  const driverRateEl = document.getElementById('driverRateTop');
  if (driverRateEl) {
    driverRateEl.textContent = maxRate > 0 ? `$${maxRate.toFixed(2)}/hr` : '—';
  }

  // 2. Remaining DOT Hours Calculation (Standard 60h limit)
  const dotLimit = 60.0;
  const totalWorked = Number(data.total_hours) || 0.0;
  const dotRemaining = Math.max(0.0, dotLimit - totalWorked);

  const dotRemainingEl = document.getElementById('kpiDotRemaining');
  const dotSubTextEl = document.getElementById('kpiDotSubText');

  if (dotRemainingEl) {
    dotRemainingEl.textContent = dotRemaining.toFixed(2);
    if (dotRemaining <= 0) {
      dotRemainingEl.className = 'font-bold text-sm sm:text-base text-[#dc3545]';
    } else if (dotRemaining < 10) {
      dotRemainingEl.className = 'font-bold text-sm sm:text-base text-[#b02a37]';
    } else if (dotRemaining < 15) {
      dotRemainingEl.className = 'font-bold text-sm sm:text-base text-[#856404]';
    } else {
      dotRemainingEl.className = 'font-bold text-sm sm:text-base text-[#198754]';
    }
  }

  if (dotSubTextEl) {
    dotSubTextEl.textContent = `/ ${dotLimit.toFixed(2)}h`;
  }

  // 3. Render Shifts Table with activeRow & update week-scoped Punch Audits
  renderShiftsTable(data.shifts || []);
  renderAuditHistoryForCurrentWeek();
}

// Render the primary Time Card table (Responsive Mobile + Full Desktop)
function renderShiftsTable(shifts) {
  const tbody = document.getElementById('shiftsTableBody');
  tbody.innerHTML = '';

  if (shifts.length === 0) {
    tbody.innerHTML = `<tr><td colspan="9" class="p-6 text-center text-[#6c757d]">No shifts recorded for this week.</td></tr>`;
    return;
  }

  shifts.forEach(shift => {
    const hasPunches = (shift.total_hours > 0) || (shift.pay_code && !shift.pay_code.includes('No Card'));
    const isExpanded = expandedRows.has(shift.date);
    const details = shift.details || [];
    const auditHistory = shift.audit_history || [];

    const tr = document.createElement('tr');
    tr.dataset.date = shift.date || '';
    tr.className = `timecard-card cursor-pointer select-none transition-colors ${isExpanded
      ? 'activeRow font-medium'
      : hasPunches
        ? 'hover:bg-[#f8f9fa]'
        : 'opacity-50 hover:bg-[#f8f9fa]'
      }`;

    tr.onclick = (e) => {
      if (e.target.closest('button')) return;
      if (hasPunches) toggleActiveRow(shift.date);
    };

    const chevronIcon = hasPunches
      ? `<i class="fa-solid fa-chevron-${isExpanded ? 'up text-[#f59e0b]' : 'down text-[#6c757d]'} text-xs"></i>`
      : '';

    const formattedDateStr = formatShiftDate(shift.date, shift.day_name, currentWeekData ? currentWeekData.week_end_date : null);

    // Desktop Punch Displays
    const startClockSafe = escapePaycheckHtml(shift.start_time_clock || '');
    const endClockSafe = escapePaycheckHtml(shift.end_time_clock || '');
    const payCodeSafe = escapePaycheckHtml(shift.pay_code || 'No Card');
    const formattedDateSafe = escapePaycheckHtml(formattedDateStr);

    const startDisplay = shift.start_time_dec !== null && shift.start_time_dec !== undefined
      ? `${shift.start_time_dec.toFixed(2)}${shift.is_late ? '*' : ''} <span class="text-[11px] text-[#6c757d] block font-normal">${startClockSafe}</span>`
      : '<span class="text-[#adb5bd]">N/A</span>';

    const endDisplay = shift.end_time_dec !== null && shift.end_time_dec !== undefined
      ? `${shift.end_time_dec.toFixed(2)} <span class="text-[11px] text-[#6c757d] block font-normal">${endClockSafe}</span>`
      : '<span class="text-[#adb5bd]">N/A</span>';

    const mealDisplay = shift.meal_unpaid_hours > 0
      ? `${shift.meal_unpaid_hours.toFixed(2)} <span class="text-[11px] text-[#6c757d] block font-normal">${Math.round(shift.meal_unpaid_hours * 60)}m</span>`
      : '<span class="text-[#adb5bd]">N/A</span>';

    // Mobile Compact Punches Display (fits Start, End, and Meal inside 1 column on phones)
    const mobilePunchDisplay = (shift.start_time_dec !== null && shift.start_time_dec !== undefined)
      ? `<div class="font-semibold text-[#212529] whitespace-nowrap">${shift.start_time_dec.toFixed(2)}${shift.is_late ? '*' : ''} - ${shift.end_time_dec !== null && shift.end_time_dec !== undefined ? shift.end_time_dec.toFixed(2) : 'N/A'}</div>
         <div class="text-[10px] text-[#6c757d] font-normal whitespace-nowrap">${startClockSafe} - ${endClockSafe}${shift.meal_unpaid_hours > 0 ? ` • ${Math.round(shift.meal_unpaid_hours * 60)}m meal` : ''}</div>`
      : '<span class="text-[#adb5bd]">N/A</span>';

    const rateDisplay = shift.pay_rate > 0 ? shift.pay_rate.toFixed(2) : '0.00';
    const hoursDisplay = shift.total_hours > 0 ? shift.total_hours.toFixed(2) : '0.00';
    const grossDisplay = shift.gross_pay > 0 ? shift.gross_pay.toFixed(2) : '0.00';

    tr.innerHTML = `
      <td class="text-center w-6 sm:w-8 px-1.5 sm:px-2 py-2.5 sm:py-3">${chevronIcon}</td>
      <td class="font-bold text-[#212529]">
        <div class="flex flex-wrap items-center gap-1">
          <span class="whitespace-nowrap">${formattedDateSafe}</span>
          ${shift.is_late ? `
            <span title="Late punch" class="text-[9px] sm:text-[10px] font-bold text-[#b02a37] bg-[#f8d7da] px-1 py-0.2 rounded border border-[#f5c6cb]">
              *LATE
            </span>
          ` : ''}
          ${auditHistory.length > 0 ? `
            <span title="${auditHistory.length} punch modification(s) detected" class="text-[9px] sm:text-[10px] font-bold text-[#856404] bg-[#fff3cd] px-1 py-0.2 rounded border border-[#ffeeba]">
              <i class="fa-solid fa-clock-rotate-left"></i> ${auditHistory.length}
            </span>
          ` : ''}
        </div>
        <div class="sm:hidden text-[10px] font-normal text-[#6c757d] mt-0.5">${payCodeSafe}</div>
      </td>
      <td class="hidden sm:table-cell text-[#495057] font-medium">${payCodeSafe}</td>
      <td class="text-right font-medium">
        <div class="sm:hidden">${mobilePunchDisplay}</div>
        <div class="hidden sm:block">${startDisplay}</div>
      </td>
      <td class="hidden sm:table-cell text-right font-medium">${endDisplay}</td>
      <td class="hidden sm:table-cell text-right font-medium">${mealDisplay}</td>
      <td class="hidden sm:table-cell text-right font-mono text-[#495057]">${rateDisplay}</td>
      <td class="text-right font-bold text-[#1e293b]">
        <span>${hoursDisplay}</span>
        ${shift.pay_rate > 0 ? `<span class="sm:hidden block text-[10px] font-mono font-normal text-[#6c757d]">$${rateDisplay}/h</span>` : ''}
      </td>
      <td class="text-right font-bold text-[#212529]">${grossDisplay}</td>
    `;
    tbody.appendChild(tr);

    // Expandable activeRow Activity Breakdown
    if (isExpanded && hasPunches) {
      const accTr = document.createElement('tr');
      accTr.className = 'acc-row bg-white';

      let innerHtml = '';
      if (details.length === 0) {
        innerHtml = `
          <div class="p-3 text-center text-xs text-[#6c757d] italic">
            No inner activity split breakdown recorded.
          </div>
        `;
      } else {
        let rowsHtml = '';
        let mobileCardsHtml = '';
        let totStHrs = 0, totStAmt = 0, totOtHrs = 0, totOtAmt = 0, totDtHrs = 0, totDtAmt = 0, totFlatAmt = 0;

        for (let i = 0; i < details.length; i++) {
          const d = details[i];
          totStHrs += d.st_hrs || 0;
          totStAmt += d.st_amt || 0;
          totOtHrs += d.ot_hrs || 0;
          totOtAmt += d.ot_amt || 0;
          totDtHrs += d.dt_hrs || 0;
          totDtAmt += d.dt_amt || 0;
          totFlatAmt += d.flat_amt || 0;

          const transSafe = escapePaycheckHtml(d.trans_type || 'Timecard');
          const opSafe = escapePaycheckHtml(d.op_type || 'STD');
          const centerSafe = escapePaycheckHtml(d.center || '');
          const sortSafe = escapePaycheckHtml(d.sort || '');
          const activitySafe = escapePaycheckHtml(d.activity || 'SHIFT ACTIVITY');

          rowsHtml += `
            <tr class="hover:bg-[#f8f9fa]">
              <td>${transSafe}</td>
              <td>${opSafe}</td>
              <td>${centerSafe}</td>
              <td>${sortSafe}</td>
              <td class="font-semibold text-[#1e293b]">${activitySafe}</td>
              <td class="text-right font-mono">${formatDecimal(d.rate)}</td>
              <td class="text-right font-mono">${formatDecimal(d.st_hrs)}</td>
              <td class="text-right font-mono">${formatDecimal(d.st_amt)}</td>
              <td class="text-right font-mono">${formatDecimal(d.ot_hrs)}</td>
              <td class="text-right font-mono">${formatDecimal(d.ot_amt)}</td>
              <td class="text-right font-mono">${formatDecimal(d.dt_hrs)}</td>
              <td class="text-right font-mono">${formatDecimal(d.dt_amt)}</td>
              <td class="text-right font-mono">${formatDecimal(d.flat_amt)}</td>
            </tr>`;

          mobileCardsHtml += `
            <div class="p-2.5 rounded border border-[#dee2e6] bg-white space-y-1.5 text-xs">
              <div class="flex items-center justify-between border-b border-[#f1f3f5] pb-1">
                <span class="font-bold text-[#1e293b]">${activitySafe}</span>
                <span class="font-mono text-[11px] font-semibold text-[#495057]">$${formatDecimal(d.rate)}/hr</span>
              </div>
              <div class="text-[10px] text-[#6c757d] flex items-center gap-2">
                <span>${transSafe}</span>
                <span>•</span>
                <span>${opSafe} ${centerSafe ? `#${centerSafe}` : ''}</span>
              </div>
              <div class="grid grid-cols-3 gap-1.5 pt-0.5 text-[11px]">
                <div class="bg-[#f8f9fa] px-2 py-1 rounded">
                  <span class="text-[#6c757d] block text-[10px]">ST</span>
                  <span class="font-mono font-bold">${formatDecimal(d.st_hrs)}h</span>
                  <span class="font-mono text-[10px] text-[#495057] block">$${formatDecimal(d.st_amt)}</span>
                </div>
                <div class="bg-[#f8f9fa] px-2 py-1 rounded">
                  <span class="text-[#6c757d] block text-[10px]">OT</span>
                  <span class="font-mono font-bold text-[#b02a37]">${formatDecimal(d.ot_hrs)}h</span>
                  <span class="font-mono text-[10px] text-[#b02a37] block">$${formatDecimal(d.ot_amt)}</span>
                </div>
                <div class="bg-[#f8f9fa] px-2 py-1 rounded">
                  <span class="text-[#6c757d] block text-[10px]">DT</span>
                  <span class="font-mono font-bold">${formatDecimal(d.dt_hrs)}h</span>
                  <span class="font-mono text-[10px] text-[#495057] block">$${formatDecimal(d.dt_amt)}</span>
                </div>
              </div>
            </div>`;
        }

        // Punch modifications notice if this shift was altered
        let punchModNotice = '';
        if (auditHistory.length > 0) {
          punchModNotice = `
            <div class="mb-2.5 p-2.5 rounded bg-[#fff3cd] border border-[#ffeeba] text-xs text-[#856404] flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <i class="fa-solid fa-triangle-exclamation text-[#856404]"></i>
                <span><b>Punch Modification Detected:</b> Punches for this date were changed mid-week.</span>
              </div>
              <button type="button" class="jump-audit-tab-btn text-xs font-bold underline text-[#1e293b] hover:text-black cursor-pointer">
                View in Punch Auditor &gt;&gt;
              </button>
            </div>
          `;
        }

        innerHtml = `
          <div class="p-2.5 sm:p-4 space-y-2.5 bg-[#fdfdfd] border-b border-[#dee2e6]">
            ${punchModNotice}
            <!-- Mobile Segment Breakdown Cards -->
            <div class="sm:hidden space-y-2">
              ${mobileCardsHtml}
              <div class="p-2.5 rounded border border-[#ffeeba] bg-[#fdfaf0] text-xs flex items-center justify-between font-bold text-[#1e293b]">
                <span>Daily Total</span>
                <span class="font-mono">ST: ${formatDecimal(totStHrs)}h ($${formatDecimal(totStAmt)}) • OT: <b class="text-[#b02a37]">${formatDecimal(totOtHrs)}h ($${formatDecimal(totOtAmt)})</b></span>
              </div>
            </div>

            <!-- Desktop Full 13-Column Breakdown Table -->
            <div class="hidden sm:block overflow-x-auto border border-[#dee2e6] rounded">
              <table class="w-full text-left text-xs table-bordered">
                <thead>
                  <tr>
                    <th>TransType</th>
                    <th>OPType</th>
                    <th>Center</th>
                    <th>Sort</th>
                    <th>Activity</th>
                    <th class="text-right">Rate</th>
                    <th class="text-right">ST Hrs</th>
                    <th class="text-right">ST Amt</th>
                    <th class="text-right">OT Hrs</th>
                    <th class="text-right">OT Amt</th>
                    <th class="text-right">DT Hrs</th>
                    <th class="text-right">DT Amt</th>
                    <th class="text-right">Flat Amt</th>
                  </tr>
                </thead>
                <tbody>
                  ${rowsHtml}
                  <tr class="dailyTotalRow">
                    <td>Daily Total</td>
                    <td colspan="5"></td>
                    <td class="text-right font-mono font-bold">${formatDecimal(totStHrs)}</td>
                    <td class="text-right font-mono font-bold">${formatDecimal(totStAmt)}</td>
                    <td class="text-right font-mono font-bold text-[#b02a37]">${formatDecimal(totOtHrs)}</td>
                    <td class="text-right font-mono font-bold text-[#b02a37]">${formatDecimal(totOtAmt)}</td>
                    <td class="text-right font-mono font-bold">${formatDecimal(totDtHrs)}</td>
                    <td class="text-right font-mono font-bold">${formatDecimal(totDtAmt)}</td>
                    <td class="text-right font-mono font-bold">${formatDecimal(totFlatAmt)}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        `;
      }

      accTr.innerHTML = `<td colspan="9" class="p-0">${innerHtml}</td>`;
      const jumpAuditBtn = accTr.querySelector('.jump-audit-tab-btn');
      if (jumpAuditBtn) {
        jumpAuditBtn.addEventListener('click', () => {
          const tabAudit = document.getElementById('tabAudit');
          if (tabAudit) tabAudit.click();
        });
      }
      tbody.appendChild(accTr);
    }
  });
}

// Load Time Off Entitlement Bank
async function loadTimeOff() {
  try {
    const res = await fetch('/api/timeoff');
    const data = await res.json();
    const profile = data.profile;
    const entitlements = data.entitlements || [];

    const empNameEl = document.getElementById('timeOffEmpName');
    const empIdEl = document.getElementById('timeOffEmpId');
    if (empNameEl) empNameEl.textContent = (profile && profile.emp_name) ? profile.emp_name : '—';
    if (empIdEl) empIdEl.textContent = (profile && profile.emp_id) ? profile.emp_id : '—';

    // Update vacation pill in tab
    const vacPill = document.getElementById('vacationPill');
    if (vacPill) {
      const vac = entitlements.find(e => e.timeoff_type === 'VAC' || e.title === 'Vacation');
      if (vac) {
        vacPill.textContent = `${formatDecimal(vac.available_time)} ${(vac.time_basis || 'h').toLowerCase()}`;
      } else {
        vacPill.textContent = '0.0h';
      }
    }

    const tbody = document.getElementById('entitlementsTableBody');
    tbody.innerHTML = '';

    if (entitlements.length === 0) {
      tbody.innerHTML = `<tr><td colspan="4" class="p-6 text-center text-[#6c757d]">No entitlement records found.</td></tr>`;
      return;
    }

    entitlements.forEach(item => {
      const tr = document.createElement('tr');
      tr.className = 'hover:bg-[#f8f9fa]';
      tr.innerHTML = `
        <td class="font-bold text-[#1e293b]">${escapePaycheckHtml(item.title)}</td>
        <td class="font-bold font-mono text-[#212529]">${formatDecimal(item.available_time)}</td>
        <td class="text-[#495057]">${escapePaycheckHtml(item.time_basis)}</td>
        <td class="font-mono text-[#6c757d]">${escapePaycheckHtml(item.next_earn_date || 'N/A')}</td>
      `;
      tbody.appendChild(tr);
    });
  } catch (err) {
    console.error('Failed to load time off:', err);
  }
}

// Load Punch Change Audits + Official Portal Corrections (Who Modified) scoped to the selected week
async function loadAuditHistory(suppressNotify = false) {
  try {
    const [auditRes, corrRes] = await Promise.all([
      fetch('/api/audit-history'),
      fetch('/api/corrections').catch(() => null)
    ]);
    const data = await auditRes.json();
    allAuditLogs = data.audit_logs || [];
    if (corrRes && corrRes.ok) {
      const corrData = await corrRes.json();
      allCorrectionsList = Array.isArray(corrData.corrections) ? corrData.corrections : [];
    } else {
      allCorrectionsList = [];
    }
    if (suppressNotify) {
      allAuditLogs.forEach(a => {
        if (a && a.date && a.field_name) {
          const sig = `${a.week_end_date || ''}|${a.date}|${a.field_name}|${a.old_value || ''}|${a.new_value || ''}`;
          notifiedAuditSignatures.add(sig);
        }
      });
    }
    renderAuditHistoryForCurrentWeek();
  } catch (err) {
    console.error('Failed to load audit history:', err);
  }
}

function findModifierForAuditLog(auditLog) {
  if (!auditLog || !allCorrectionsList.length) return null;
  const fieldLower = String(auditLog.field_name || '').toLowerCase();
  const dateParts = String(auditLog.date || '').split('-');
  const usDate = dateParts.length === 3 ? `${dateParts[1]}/${dateParts[2]}/${dateParts[0]}` : '';
  const usDateShort = dateParts.length === 3 ? `${parseInt(dateParts[1], 10)}/${parseInt(dateParts[2], 10)}/${dateParts[0]}` : '';

  const shiftMs = dateParts.length === 3 ? Date.UTC(parseInt(dateParts[0], 10), parseInt(dateParts[1], 10) - 1, parseInt(dateParts[2], 10)) : null;
  const weParts = String(auditLog.week_end_date || '').split('-');
  const weekEndMs = weParts.length === 3 ? Date.UTC(parseInt(weParts[0], 10), parseInt(weParts[1], 10) - 1, parseInt(weParts[2], 10)) : shiftMs;

  const parseCorrDateMs = (ts) => {
    const s = String(ts || '');
    const mIso = s.match(/(\d{4})-(\d{2})-(\d{2})/);
    if (mIso) return Date.UTC(parseInt(mIso[1], 10), parseInt(mIso[2], 10) - 1, parseInt(mIso[3], 10));
    const mUs = s.match(/(\d{1,2})\/(\d{1,2})\/(\d{4})/);
    if (mUs) return Date.UTC(parseInt(mUs[3], 10), parseInt(mUs[1], 10) - 1, parseInt(mUs[2], 10));
    return null;
  };

  const isFieldMatch = (itemLower) =>
    (fieldLower.includes('start') && (itemLower.includes('start') || itemLower.includes('in'))) ||
    (fieldLower.includes('end') && (itemLower.includes('end') || itemLower.includes('out'))) ||
    (fieldLower.includes('meal') && (itemLower.includes('meal') || itemLower.includes('unpaid') || itemLower.includes('lunch'))) ||
    (fieldLower.includes('pay code') && (itemLower.includes('pay') || itemLower.includes('code')));

  const monthMap = { jan: '01', feb: '02', mar: '03', apr: '04', may: '05', jun: '06', jul: '07', aug: '08', sep: '09', oct: '10', nov: '11', dec: '12' };
  const toCorrIsoDate = (tsStr) => {
    const s = String(tsStr || '').trim();
    const isoM = s.match(/(\d{4})-(\d{2})-(\d{2})/);
    if (isoM) return `${isoM[1]}-${isoM[2]}-${isoM[3]}`;
    const dmyM = s.match(/(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})/);
    if (dmyM) {
      const mm = monthMap[dmyM[2].toLowerCase()];
      if (mm) return `${dmyM[3]}-${mm}-${String(parseInt(dmyM[1], 10)).padStart(2, '0')}`;
    }
    const usM = s.match(/(\d{1,2})\/(\d{1,2})\/(\d{4})/);
    if (usM) return `${usM[3]}-${String(parseInt(usM[1], 10)).padStart(2, '0')}-${String(parseInt(usM[2], 10)).padStart(2, '0')}`;
    return '';
  };

  const hasValidEditor = (c) => {
    if (!c || !c.edited_by) return false;
    const ed = String(c.edited_by).trim().toLowerCase();
    return ed.length > 0 && ed !== 'more_vert' && ed !== 'more vert' && ed !== 'unknown';
  };

  const match = allCorrectionsList.find(c => {
    if (!hasValidEditor(c)) return false;
    const itemLower = String(c.item || '').toLowerCase();
    const corrIso = toCorrIsoDate(c.timestamp);
    const dateMatches = (auditLog.date && corrIso === auditLog.date)
      || (usDate && String(c.timestamp || '').includes(usDate))
      || (usDateShort && String(c.timestamp || '').includes(usDateShort));
    return isFieldMatch(itemLower) && dateMatches;
  }) || allCorrectionsList.find(c => {
    if (!hasValidEditor(c)) return false;
    const corrIso = toCorrIsoDate(c.timestamp);
    return !!(auditLog.date && corrIso === auditLog.date);
  }) || allCorrectionsList.find(c => {
    // Match next-morning supervisor edits within [shiftDate .. weekEnd + 4d]
    if (!hasValidEditor(c)) return false;
    const corrIso = toCorrIsoDate(c.timestamp);
    const corrMs = corrIso ? Date.parse(`${corrIso}T00:00:00`) : parseCorrDateMs(c.timestamp);
    if (Number.isFinite(corrMs) && Number.isFinite(shiftMs) && Number.isFinite(weekEndMs)) {
      return corrMs >= (shiftMs - 86400000) && corrMs <= (weekEndMs + 4 * 86400000) && isFieldMatch(String(c.item || '').toLowerCase());
    }
    return false;
  });

  return match || null;
}

function renderAuditHistoryForCurrentWeek() {
  const activeWeekEnd = currentWeekData ? currentWeekData.week_end_date : '';
  const weekLabelEl = document.getElementById('auditWeekLabel');
  if (weekLabelEl) {
    weekLabelEl.textContent = activeWeekEnd ? `Week Ending ${activeWeekEnd}` : 'Current Week';
  }

  // Filter & deduplicate audit logs for ONLY the currently selected (affected) week
  let logs = [];
  if (activeWeekEnd) {
    const rawLogs = allAuditLogs.filter(l => l.week_end_date === activeWeekEnd);
    if (rawLogs.length === 0 && currentWeekData && Array.isArray(currentWeekData.shifts)) {
      currentWeekData.shifts.forEach(s => {
        if (Array.isArray(s.audit_history)) {
          s.audit_history.forEach(a => rawLogs.push(a));
        }
      });
    }
    const seenAuditKeys = new Set();
    rawLogs.forEach(l => {
      if (!l) return;
      const k = `${l.week_end_date || activeWeekEnd}|${l.date || ''}|${l.field_name || ''}|${l.old_value || ''}|${l.new_value || ''}`;
      if (!seenAuditKeys.has(k)) {
        seenAuditKeys.add(k);
        logs.push(l);
      }
    });
  }

  const badge = document.getElementById('auditBadge');
  if (badge) {
    if (logs.length > 0) {
      badge.textContent = logs.length;
      badge.classList.remove('hidden');
    } else {
      badge.classList.add('hidden');
    }
  }

  const tbody = document.getElementById('auditTableBody');
  if (!tbody) return;
  tbody.innerHTML = '';

  if (logs.length === 0) {
    const msg = activeWeekEnd
      ? `No punch modifications detected for week ending ${escapePaycheckHtml(activeWeekEnd)}.`
      : 'No punch modifications detected yet.';
    tbody.innerHTML = `<tr><td colspan="7" class="p-6 text-center text-[#6c757d]">${msg}</td></tr>`;
  } else {
    logs.forEach(l => {
      const tr = document.createElement('tr');
      tr.className = 'hover:bg-[#f8f9fa]';

      const diffText = formatDiffMinutes(l.diff_num, l.field_name);
      const isNegative = l.diff_num < 0;
      const diffBadgeClass = l.diff_num !== 0
        ? (isNegative ? 'bg-[#f8d7da] text-[#721c24] border-[#f5c6cb]' : 'bg-[#d1e7dd] text-[#0f5132] border-[#badbcc]')
        : 'text-[#6c757d]';

      const corr = findModifierForAuditLog(l);
      const rawEditorName = corr && corr.edited_by && corr.edited_by.toLowerCase() !== 'more_vert' ? corr.edited_by.trim() : '';
      const modifierHtml = rawEditorName
        ? `<div class="font-semibold text-[#1e293b]">Edited by ${escapePaycheckHtml(rawEditorName)}</div>${corr.reason_code ? `<div class="text-[10px] text-[#6c757d]">${escapePaycheckHtml(corr.reason_code)}</div>` : ''}`
        : '<span class="text-[#6c757d] text-[11px]">Portal Edit</span>';

      tr.innerHTML = `
        <td class="font-mono text-xs text-[#6c757d] whitespace-nowrap">${escapePaycheckHtml(l.detected_at || '-')}</td>
        <td class="font-bold text-[#212529] whitespace-nowrap">${escapePaycheckHtml(l.date)}</td>
        <td class="font-bold text-[#1e293b] whitespace-nowrap">
          <span class="px-2 py-0.5 rounded bg-[#f8f9fa] border border-[#dee2e6]">${escapePaycheckHtml(l.field_name)}</span>
        </td>
        <td class="font-mono text-xs line-through text-[#dc3545]">${escapePaycheckHtml(l.old_value || '-')}</td>
        <td class="font-mono text-xs font-bold text-[#198754]">${escapePaycheckHtml(l.new_value || '-')}</td>
        <td class="text-xs whitespace-nowrap">${modifierHtml}</td>
        <td class="text-right">
          <span class="font-mono text-xs font-bold px-2 py-0.5 rounded border ${diffBadgeClass}">
            ${diffText}
          </span>
        </td>
      `;
      tbody.appendChild(tr);
    });
  }
}

let isUserLoggedIn = false;

function updateAuthGateUI(hasSyncedWeeks = false) {
  const loginRequiredView = document.getElementById('loginRequiredView');
  const dashboardContent = document.getElementById('dashboardContent');
  const weekSelectContainer = document.getElementById('weekSelectContainer');
  const authBtn = document.getElementById('authBtn');
  const showDashboard = isUserLoggedIn || hasSyncedWeeks || !!currentWeekData || (Array.isArray(activeWeeksList) && activeWeeksList.length > 0);

  if (loginRequiredView) {
    loginRequiredView.classList.toggle('hidden', showDashboard);
  }
  if (dashboardContent) {
    dashboardContent.classList.toggle('hidden', !showDashboard);
  }
  if (weekSelectContainer) {
    weekSelectContainer.classList.toggle('hidden', !showDashboard);
    weekSelectContainer.classList.toggle('flex', showDashboard);
  }
  if (authBtn) {
    authBtn.classList.toggle('hidden', !showDashboard);
    authBtn.classList.toggle('flex', showDashboard);
  }
  if (typeof window._updateSidebarAuthState === 'function') {
    window._updateSidebarAuthState();
  }
  refreshBatteryOptimizationNotice();
}

// Check active authentication status with portal
async function checkAuthStatus(skipGateUpdate = false) {
  const authDot = document.getElementById('authDot');
  const authLabel = document.getElementById('authLabel');
  const authBtn = document.getElementById('authBtn');
  const syncBtn = document.getElementById('syncBtn');

  try {
    const res = await fetch('/api/auth/status');
    const data = await res.json();
    isUserLoggedIn = !!data.logged_in;
    const showDashboard = isUserLoggedIn || !!currentWeekData;

    if (isUserLoggedIn) {
      if (authDot) authDot.className = 'w-2 h-2 rounded-full bg-[#dc3545]';
      if (authLabel) authLabel.textContent = 'Log Out';
      if (authBtn) {
        authBtn.className = 'px-2.5 py-1.5 text-xs font-bold rounded border border-[#f5c6cb] bg-[#f8d7da] text-[#721c24] hover:bg-[#f1b0b7] flex items-center gap-1.5 shadow-sm transition-colors cursor-pointer whitespace-nowrap';
        authBtn.title = 'Click to log out.';
      }
      if (syncBtn) {
        syncBtn.classList.remove('hidden');
        syncBtn.classList.add('flex');
      }
    } else {
      if (authDot) authDot.className = 'w-2 h-2 rounded-full bg-[#198754] animate-pulse';
      if (authLabel) authLabel.textContent = 'Log In';
      if (authBtn) {
        authBtn.className = (showDashboard ? 'flex ' : 'hidden ') + 'px-2.5 py-1.5 text-xs font-bold rounded border border-[#ffeeba] bg-[#fff3cd] text-[#856404] hover:bg-[#ffe8a1] items-center gap-1.5 shadow-sm transition-colors cursor-pointer whitespace-nowrap';
        authBtn.title = 'Not authenticated. Click to log in.';
      }
      if (syncBtn) {
        syncBtn.classList.add('hidden');
        syncBtn.classList.remove('flex');
      }
    }
    if (!skipGateUpdate) updateAuthGateUI();
  } catch (err) {
    console.error('Failed to check auth status:', err);
    if (authLabel) authLabel.textContent = 'Log In';
    if (syncBtn) {
      syncBtn.classList.add('hidden');
      syncBtn.classList.remove('flex');
    }
    if (!skipGateUpdate) updateAuthGateUI();
  }
}

// Start interactive login flow to get authentication out of the way upfront
async function startLoginFlow() {
  isSilentSync = false;
  syncPollStartedAt = Date.now();
  const banner = document.getElementById('statusBanner');
  const stageTitle = document.getElementById('syncStageTitle');
  const statusMsg = document.getElementById('statusMessage');
  const progressBar = document.getElementById('syncProgressBar');
  const percentBadge = document.getElementById('syncPercentBadge');
  const syncBtn = document.getElementById('syncBtn');
  const syncIcon = document.getElementById('syncIcon');
  const syncDetails = document.getElementById('syncDetails');
  const syncPing = document.getElementById('syncPing');

  banner.classList.remove('hidden');
  if (syncPing) syncPing.classList.remove('hidden');
  stageTitle.textContent = 'Awaiting Portal Login';
  statusMsg.textContent = 'Opening portal sign-in...';
  syncDetails.textContent = 'Complete sign-in & 2FA in window';
  if (window.TvcUi) window.TvcUi.setProgress(progressBar, 15);
  else if (progressBar.style && progressBar.style.setProperty) progressBar.style.setProperty('--progress', '15%');
  percentBadge.textContent = 'Auth';
  syncBtn.disabled = true;
  syncIcon.classList.add('fa-spin');

  try {
    const res = await fetch('/api/auth/login', { method: 'POST' });
    if (!res.ok) {
      let errMsg = `Could not open login window (HTTP ${res.status})`;
      try {
        const errData = await res.json();
        if (errData && errData.message) errMsg = errData.message;
      } catch (e) {}
      if (res.status === 409) {
        statusMsg.textContent = 'A login window is already open — check your taskbar or close it and try again.';
        if (pollStatusInterval) clearInterval(pollStatusInterval);
        pollStatusInterval = setInterval(checkSyncStatus, 800);
        return;
      }
      throw new Error(errMsg);
    }
    if (pollStatusInterval) clearInterval(pollStatusInterval);
    pollStatusInterval = setInterval(checkSyncStatus, 800);
  } catch (err) {
    statusMsg.textContent = err.message || 'Could not start login flow.';
    syncBtn.disabled = false;
    syncIcon.classList.remove('fa-spin');
    if (syncPing) syncPing.classList.add('hidden');
  }
}

// Log out of portal session and clear synced data
async function logoutUser() {
  const confirmed = confirm('Log out of your session and clear synced data from this device?');
  if (!confirmed) return;

  try {
    const res = await fetch('/api/auth/logout', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ clear_data: true })
    });
    if (res.ok) {
      isUserLoggedIn = false;
      weekDetailsCache.clear();
      knownWorkedDaysByWeek.clear();
      notifiedShiftDates.clear();
      notifiedAuditSignatures.clear();
      notifiedOptionBankSignatures.clear();
      expandedRows.clear();
      currentWeekData = null;
      const banner = document.getElementById('statusBanner');
      if (banner) banner.classList.add('hidden');
      const toast = document.getElementById('newTimecardToast');
      if (toast) toast.classList.add('hidden');
      try {
        if ('caches' in window && caches.keys) {
          const cacheNames = await caches.keys();
          await Promise.all(cacheNames.map(k => caches.delete(k)));
        }
      } catch (e) { }
      await checkAuthStatus();
      await Promise.all([
        loadWeeks(),
        loadTimeOff(),
        loadAuditHistory(),
        loadPaychecks()
      ]);
    }
  } catch (err) {
    alert(`Failed to log out: ${err.message}`);
  }
}

// Trigger Sync
// maxWeeks = 0 -> Sync All 8+ weeks + Time Off Bank (Initial login)
// maxWeeks = 1 -> Refresh ONLY the current Pending week (skips the 7 Finalized weeks)
// silent = true -> Smart Daily Auto-Check in background without showing progress banner
async function triggerSync(headless = true, maxWeeks = 0, syncTimeoff = true, silent = false) {
  if (!isUserLoggedIn && headless) {
    if (silent) return;
    const proceed = confirm("You are not logged in yet.\n\nClick OK to open the login window now, complete 2FA, and authenticate your session first.");
    if (proceed) {
      return triggerSync(false, maxWeeks, syncTimeoff, false);
    }
    return;
  }

  isSilentSync = !!silent;
  syncPollStartedAt = Date.now();
  lastSmartCheckAt = Date.now();

  const syncBtn = document.getElementById('syncBtn');
  const syncIcon = document.getElementById('syncIcon');
  const banner = document.getElementById('statusBanner');
  const statusMsg = document.getElementById('statusMessage');
  const stageTitle = document.getElementById('syncStageTitle');
  const percentBadge = document.getElementById('syncPercentBadge');
  const progressBar = document.getElementById('syncProgressBar');
  const syncDetails = document.getElementById('syncDetails');
  const syncPing = document.getElementById('syncPing');

  if (!isSilentSync) {
    if (window._tvcBannerHideTimer) {
      clearTimeout(window._tvcBannerHideTimer);
      window._tvcBannerHideTimer = null;
    }
    syncBtn.disabled = true;
    syncIcon.classList.add('fa-spin');
    banner.classList.remove('hidden');
    if (syncPing) syncPing.classList.remove('hidden');

    const isCurrentWeekOnly = maxWeeks === 1;
    stageTitle.textContent = !headless
      ? 'Opening login window upfront...'
      : (isCurrentWeekOnly ? 'Refreshing Current Week Only...' : 'Syncing All 8+ Weeks...');
    percentBadge.textContent = '10%';
    if (window.TvcUi) window.TvcUi.setProgress(progressBar, 10);
    else if (progressBar.style && progressBar.style.setProperty) progressBar.style.setProperty('--progress', '10%');
    statusMsg.textContent = !headless
      ? 'Please enter your credentials and 2FA...'
      : (isCurrentWeekOnly
        ? 'Checking only the current Pending week (skipping finalized weeks)...'
        : 'Syncing all 8+ weeks and Time Off Bank in background...');
    syncDetails.textContent = !headless
      ? 'Awaiting 2FA completion...'
      : (isCurrentWeekOnly ? 'Fast 1-week sync' : 'Full multi-week sync');
  }

  try {
    await fetch('/api/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ max_weeks: maxWeeks, headless: headless, sync_timeoff: syncTimeoff })
    });

    if (pollStatusInterval) clearInterval(pollStatusInterval);
    pollStatusInterval = setInterval(checkSyncStatus, 800);
  } catch (err) {
    console.error('Sync request failed:', err);
    if (!isSilentSync) {
      syncBtn.disabled = false;
      syncIcon.classList.remove('fa-spin');
      stageTitle.textContent = 'Sync Failed to Start';
      statusMsg.textContent = err.message;
    }
    isSilentSync = false;
  }
}

// Check Sync Status & Update Progression Bar
async function checkSyncStatus() {
  if (isCheckingSyncStatus) return;
  isCheckingSyncStatus = true;
  try {
    if (syncPollStartedAt > 0 && (Date.now() - syncPollStartedAt) > 220000) {
      if (window.TimecardBridge && typeof window.TimecardBridge.finishSync === 'function') {
        window.TimecardBridge.finishSync(false, 'Sync timed out. Please tap Sync or Log In to retry.', 0, false);
      }
    }
    const data = await fetchJsonWithTimeout('/api/status', {}, 12000);
    const banner = document.getElementById('statusBanner');
    const syncBtn = document.getElementById('syncBtn');
    const syncIcon = document.getElementById('syncIcon');
    const statusMsg = document.getElementById('statusMessage');
    const stageTitle = document.getElementById('syncStageTitle');
    const percentBadge = document.getElementById('syncPercentBadge');
    const progressBar = document.getElementById('syncProgressBar');
    const syncDetails = document.getElementById('syncDetails');
    const syncPing = document.getElementById('syncPing');

    if (!isSilentSync) {
      const pct = Math.max(5, Math.min(100, data.percent || 0));
      if (window.TvcUi) window.TvcUi.setProgress(progressBar, pct);
      else if (progressBar.style && progressBar.style.setProperty) progressBar.style.setProperty('--progress', `${pct}%`);
      percentBadge.textContent = `${pct}%`;

      if (data.stage) stageTitle.textContent = data.stage;
      if (data.message) statusMsg.textContent = data.message;
      if (data.stage && data.message) {
        syncDetails.textContent = `${pct}% complete`;
      }

      if (data.requires_login) {
        syncDetails.textContent = 'Session authentication required';
        statusMsg.textContent = data.message || 'Please sign in to authenticate your session.';
      }
    }

    if (!data.sync_in_progress) {
      const wasSilent = isSilentSync;
      isSilentSync = false;
      syncPollStartedAt = 0;
      clearInterval(pollStatusInterval);
      pollStatusInterval = null;
      syncBtn.disabled = false;
      syncIcon.classList.remove('fa-spin');
      if (syncPing) syncPing.classList.add('hidden');

      if (!wasSilent) {
        if (window._tvcBannerHideTimer) {
          clearTimeout(window._tvcBannerHideTimer);
          window._tvcBannerHideTimer = null;
        }
        const isCleanSuccess =
          (data.latest_log && data.latest_log.status === 'SUCCESS') ||
          (!data.requires_login && (data.percent >= 100 || String(data.stage || '').toLowerCase().includes('complete')));
        if (isCleanSuccess) {
          if (window.TvcUi) window.TvcUi.setProgress(progressBar, 100);
          else if (progressBar.style && progressBar.style.setProperty) progressBar.style.setProperty('--progress', '100%');
          percentBadge.textContent = '100%';
          stageTitle.textContent = 'Sync Complete!';
          statusMsg.textContent = (data.latest_log && data.latest_log.message) || data.message || 'Sync complete!';
          window._tvcBannerHideTimer = setTimeout(() => {
            banner.classList.add('hidden');
            window._tvcBannerHideTimer = null;
          }, 3500);
        } else if (data.requires_login) {
          stageTitle.textContent = 'Login Required';
        } else {
          stageTitle.textContent = 'Sync Ended';
          if (data.latest_log && data.latest_log.message) {
            statusMsg.textContent = `${data.latest_log.status}: ${data.latest_log.message}`;
          }
          window._tvcBannerHideTimer = setTimeout(() => {
            banner.classList.add('hidden');
            window._tvcBannerHideTimer = null;
          }, 6000);
        }
      }

      const didNotifyInSync = notifySyncCycleAlerts({
        newTimecards: data.new_timecards,
        newAudits: data.new_audits,
        optionDayAlerts: data.option_day_alerts
      });

      weekDetailsCache.clear();
      if (!wasSilent) {
        expandedRows.clear(); // Ensure all day accordions start collapsed after manual sync
      }
      await checkAuthStatus();
      await Promise.all([
        loadWeeks(currentWeekData ? currentWeekData.week_end_date : null, didNotifyInSync),
        loadTimeOff(),
        loadAuditHistory(didNotifyInSync),
        loadPaychecks()
      ]);
      // Silently ensure permanent local vault and MongoDB Cloud Vault are synchronized
      try {
        fetch('/api/archive/sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({})
        }).catch(() => { });
      } catch (e) { }
    }
  } catch (err) {
    console.error('Failed to poll status:', err);
  } finally {
    isCheckingSyncStatus = false;
  }
}

// ---- Paychecks Helpers (Unified into Archive Tab) ----
function escapePaycheckHtml(str) {
  return String(str === null || str === undefined ? '' : str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatPaycheckDate(isoDate) {
  if (!isoDate) return '—';
  const m = String(isoDate).match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (m && parseInt(m[1], 10) >= 2000) return `${m[2]}/${m[3]}/${m[1]}`;
  return String(isoDate);
}

async function loadPaychecks() {
  try {
    const res = await fetch('/api/paychecks');
    if (!res.ok) return;
    const data = await res.json();
    allPaychecksList = (Array.isArray(data.paychecks) ? data.paychecks : []).filter(p => p && isValidIsoYearDate(p.pay_date));
  } catch (err) {
    console.warn('Could not load paychecks:', err);
  }
  hasLoadedPaychecks = true;
  renderArchiveSection();
}

// Tab navigation handler
function setupTabs() {
  const tabs = [
    { btnId: 'tabTimeCard', viewId: 'viewTimeCard' },
    { btnId: 'tabTimeOff', viewId: 'viewTimeOff' },
    { btnId: 'tabAudit', viewId: 'viewAudit' },
    { btnId: 'tabArchive', viewId: 'viewArchive' }
  ];

  tabs.forEach(tab => {
    const btn = document.getElementById(tab.btnId);
    if (!btn) return;

    btn.addEventListener('click', () => {
      tabs.forEach(t => {
        const otherBtn = document.getElementById(t.btnId);
        const otherView = document.getElementById(t.viewId);
        if (!otherBtn || !otherView) return;
        if (t.btnId === tab.btnId) {
          otherBtn.className = 'tab-btn px-3 sm:px-4 py-2 text-xs font-bold rounded border sm:border-0 sm:rounded-t sm:border-b-2 border-[#1e293b] text-[#1e293b] bg-white flex items-center justify-center sm:justify-start gap-1.5 shadow-sm';
          otherView.classList.remove('hidden');
        } else {
          otherBtn.className = 'tab-btn px-3 sm:px-4 py-2 text-xs font-semibold rounded border sm:border-0 border-[#dee2e6] sm:rounded-t text-[#6c757d] hover:text-[#212529] bg-white/60 sm:bg-transparent hover:bg-white flex items-center justify-center sm:justify-start gap-1.5';
          otherView.classList.add('hidden');
        }
      });
    });
  });
}

// Initialization on DOMContentLoaded
document.addEventListener('DOMContentLoaded', async () => {
  setupTabs();
  setupSmartAutoCheck();
  // Fast-path first paint: check auth + render current week from 30KB store BEFORE unhiding dashboard,
  // then defer heavy 6-year archive vault decryption until after the Time Card table is already visible on screen.
  await Promise.all([
    checkAuthStatus(true),
    loadWeeks(null, true, true)
  ]);
  refreshBatteryOptimizationNotice();
  setTimeout(() => {
    Promise.all([
      loadArchivedWeeksDeferred(),
      loadTimeOff(),
      loadAuditHistory(true),
      loadPaychecks()
    ]).catch(err => console.error('Deferred load error:', err));
  }, 50);

  const closePaycheckModalBtn = document.getElementById('closePaycheckModalBtn');
  const paycheckModal = document.getElementById('paycheckModal');
  if (closePaycheckModalBtn && paycheckModal) {
    closePaycheckModalBtn.addEventListener('click', () => paycheckModal.classList.add('hidden'));
    paycheckModal.addEventListener('click', (e) => {
      if (e.target === paycheckModal) paycheckModal.classList.add('hidden');
    });
  }

  const batteryBanner = document.getElementById('batteryOptNotice');
  if (batteryBanner) {
    batteryBanner.addEventListener('click', (e) => {
      if (e.target && e.target.closest && e.target.closest('#dismissBatteryOptBtn')) return;
      try {
        if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.requestIgnoreBatteryOptimizations === 'function') {
          window.AndroidNative.requestIgnoreBatteryOptimizations();
        }
      } catch (e2) { }
    });
  }

  const dismissBatteryBtn = document.getElementById('dismissBatteryOptBtn');
  if (dismissBatteryBtn) {
    dismissBatteryBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      try { localStorage.setItem('tvc_battery_tip_dismissed', '1'); } catch (e2) { }
      if (batteryBanner) batteryBanner.classList.add('hidden');
    });
  }

  const dismissToastBtn = document.getElementById('dismissTimecardToastBtn');
  if (dismissToastBtn) {
    dismissToastBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      const toast = document.getElementById('newTimecardToast');
      if (toast) toast.classList.add('hidden');
    });
  }

  const toastBanner = document.getElementById('newTimecardToast');
  if (toastBanner) {
    toastBanner.addEventListener('click', (e) => {
      if (e.target && e.target.closest && e.target.closest('#dismissTimecardToastBtn')) return;
      if (latestNotifiedTarget) {
        window.focusShiftFromNotification(latestNotifiedTarget.weekEndDate, latestNotifiedTarget.shiftDate);
      }
    });
  }

  const archiveYearSelect = document.getElementById('archiveYearSelect');
  if (archiveYearSelect) {
    archiveYearSelect.addEventListener('change', (e) => {
      renderArchiveSection(null, e.target.value);
    });
  }

  const archiveMonthSelect = document.getElementById('archiveMonthSelect');
  if (archiveMonthSelect) {
    archiveMonthSelect.addEventListener('change', (e) => {
      renderArchivedWeeksForMonth(e.target.value);
    });
  }

  const authBtn = document.getElementById('authBtn');
  if (authBtn) {
    authBtn.addEventListener('click', () => {
      if (!isUserLoggedIn) {
        requestBrowserNotificationPermission();
        startLoginFlow();
      } else {
        logoutUser();
      }
    });
  }

  const loginGateBtn = document.getElementById('loginGateBtn');
  if (loginGateBtn) {
    loginGateBtn.addEventListener('click', () => {
      requestBrowserNotificationPermission();
      startLoginFlow();
    });
  }

  document.getElementById('weekSelect').addEventListener('change', (e) => {
    loadWeekDetails(e.target.value);
  });

  // "Sync" button syncs current + past weeks, Time Off bank, and Dayforce paychecks
  document.getElementById('syncBtn').addEventListener('click', () => {
    requestBrowserNotificationPermission();
    triggerSync(true, 0, true);
  });

  // Keyboard navigation: Left/Right arrows step across consecutive weeks
  document.addEventListener('keydown', (e) => {
    if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement?.tagName)) return;
    const select = document.getElementById('weekSelect');
    if (!select || select.options.length <= 1) return;

    if (e.key === 'ArrowRight' && select.selectedIndex > 0) {
      select.selectedIndex -= 1;
      loadWeekDetails(select.value);
    } else if (e.key === 'ArrowLeft' && select.selectedIndex < select.options.length - 1) {
      select.selectedIndex += 1;
      loadWeekDetails(select.value);
    }
  });

  // Offline / Online network status monitor
  function updateNetworkOnlineStatus() {
    const badge = document.getElementById('offlineBadge');
    if (!badge) return;
    if (!navigator.onLine) {
      badge.classList.remove('hidden');
      badge.classList.add('flex');
    } else {
      badge.classList.remove('flex');
      badge.classList.add('hidden');
    }
  }

  window.addEventListener('online', updateNetworkOnlineStatus);
  window.addEventListener('offline', updateNetworkOnlineStatus);
  updateNetworkOnlineStatus();

  // Register 100% Offline PWA Service Worker (for iOS, Android, and Desktop)
  if ('serviceWorker' in navigator && (window.location.protocol === 'https:' || window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1' || window.location.hostname.startsWith('192.168.') || window.location.hostname.startsWith('10.'))) {
    navigator.serviceWorker.register('/sw.js', { scope: '/' })
      .then((reg) => {
        console.log('[TvC] Offline Service Worker registered:', reg.scope);
      })
      .catch((err) => {
        navigator.serviceWorker.register('/static/sw.js')
          .catch((e) => console.warn('[TvC] Service worker fallback registration error:', e));
      });
  }

  // --- Over-The-Air (OTA) & Native APK Live Updates UI Handling ---
  let latestKnownApkUrl = 'https://github.com/solotreason/TvC/releases/latest/download/Timecard-Tracker.apk';

  window.showOtaUpdateReadyBanner = function (details) {
    const banner = document.getElementById('otaUpdateBanner');
    const desc = document.getElementById('otaBannerDesc');
    if (!banner) return;
    if (desc && details && details.version) {
      desc.textContent = `Version v${details.version} (Build ${details.build || ''}) downloaded from GitHub.`;
    }
    banner.classList.remove('hidden');
    if (details && details.apk_update_available) {
      window.showApkUpdateBanner(details);
    }
  };

  window.showApkUpdateBanner = function (details) {
    if (details && details.apk_url) {
      latestKnownApkUrl = details.apk_url;
    }
    const displayVer = details ? (details.remote_version || details.version || '') : '';
    const displayApkBuild = details ? (details.remote_apk_build || details.apk_build || details.build || '') : '';
    const apkBanner = document.getElementById('apkUpdateBanner');
    const apkDesc = document.getElementById('apkBannerDesc');
    const modalBtn = document.getElementById('otaModalInstallApkBtn');
    const modalBtnText = document.getElementById('otaModalInstallApkText');
    if (apkDesc && displayVer) {
      apkDesc.textContent = `Native APK v${displayVer} (Build ${displayApkBuild}) is ready to install.`;
    }
    if (apkBanner) {
      apkBanner.classList.remove('hidden');
    }
    if (modalBtn) {
      modalBtn.classList.remove('hidden');
      if (modalBtnText && displayVer) {
        modalBtnText.textContent = `Install Native Update v${displayVer} (.APK)`;
      }
    }
  };

  window.showApkDownloadStatus = function (status) {
    const msg = document.getElementById('otaModalStatusMsg');
    const bannerBtn = document.getElementById('apkInstallBannerBtn');
    const safeMsg = escapePaycheckHtml(status && status.message ? status.message : '');
    if (status && status.downloading) {
      if (msg) msg.innerHTML = `<span class="text-[#0d6efd] font-semibold"><i class="fa-solid fa-cloud-arrow-down fa-spin mr-1"></i> ${safeMsg || 'Downloading APK from GitHub...'}</span>`;
      if (bannerBtn) bannerBtn.textContent = 'Downloading APK...';
    } else if (status && status.installing) {
      if (msg) msg.innerHTML = `<span class="text-[#198754] font-bold"><i class="fa-brands fa-android mr-1"></i> ${safeMsg || 'Launching Android installer...'}</span>`;
      if (bannerBtn) bannerBtn.textContent = 'Install APK Update';
    } else if (status && status.error) {
      if (msg) msg.innerHTML = `<span class="text-[#dc3545] font-semibold"><i class="fa-solid fa-triangle-exclamation mr-1"></i> ${safeMsg || 'APK download failed.'}</span>`;
      if (bannerBtn) bannerBtn.textContent = 'Install APK Update';
    }
  };

  async function triggerNativeApkInstall() {
    try {
      if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.downloadAndInstallApk === 'function') {
        window.AndroidNative.downloadAndInstallApk(latestKnownApkUrl);
        return;
      }
      const res = await fetch('/api/ota/install-apk', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ apk_url: latestKnownApkUrl })
      });
      if (res.ok) {
        const data = await res.json();
        if (data && data.self_install) return;
      }
    } catch (e) { }

    // Fallback for pre-2.4.7 factory APKs or web browsers: copy link + open direct download
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(latestKnownApkUrl);
      }
    } catch (e) { }
    const msg = document.getElementById('otaModalStatusMsg');
    if (msg) {
      msg.innerHTML = `<div class="text-left bg-[#ecfdf5] border border-[#a7f3d0] rounded p-2 text-[#065f46] text-[11px] space-y-1">
        <div class="font-bold"><i class="fa-solid fa-check mr-1"></i> Direct APK Link Copied to Clipboard!</div>
        <div>Paste in Chrome to install <b>v2.4.7 APK</b> once (all future APK updates install 1-tap inside the app):</div>
        <div class="font-mono text-[10px] break-all select-all bg-white p-1 rounded border border-[#a7f3d0]">${escapePaycheckHtml(latestKnownApkUrl)}</div>
      </div>`;
    }
    if (otaModal) otaModal.classList.remove('hidden');
  }

  let otaCheckTimer = null;

  window.showOtaCheckResult = function (result) {
    if (otaCheckTimer) {
      clearTimeout(otaCheckTimer);
      otaCheckTimer = null;
    }
    const msg = document.getElementById('otaModalStatusMsg');
    if (result && result.apk_update_available) {
      window.showApkUpdateBanner(result);
    }
    if (!msg) return;

    const safeVer = escapePaycheckHtml(result && result.version ? result.version : '');
    const safeErr = escapePaycheckHtml(result && result.message ? result.message : 'Check failed. Tap Check Now to retry.');
    if (result && result.apk_update_available) {
      msg.innerHTML = `<span class="text-[#059669] font-bold"><i class="fa-brands fa-android mr-1"></i> App update v${safeVer} ready — tap below to install (.APK)</span>`;
      refreshOtaModalInfo();
    } else if (result && result.up_to_date) {
      msg.innerHTML = `<span class="text-[#198754] font-bold"><i class="fa-solid fa-circle-check mr-1"></i> Up to date (v${safeVer})</span>`;
      refreshOtaModalInfo();
    } else if (result && result.downloading) {
      msg.innerHTML = `<span class="text-[#0d6efd] font-semibold"><i class="fa-solid fa-cloud-arrow-down fa-spin mr-1"></i> Downloading update v${safeVer}...</span>`;
    } else if (result && (result.update_installed || result.update_ready)) {
      msg.innerHTML = `<span class="text-[#198754] font-bold"><i class="fa-solid fa-circle-check mr-1"></i> Update v${safeVer} applied!</span>`;
      refreshOtaModalInfo();
    } else if (result && result.error) {
      msg.innerHTML = `<span class="text-[#dc3545] font-semibold"><i class="fa-solid fa-triangle-exclamation mr-1"></i> ${safeErr}</span>`;
    } else {
      msg.innerHTML = `<span class="text-[#198754] font-bold"><i class="fa-solid fa-circle-check mr-1"></i> Up to date</span>`;
    }
  };

  const otaModal = document.getElementById('otaModal');
  const closeOtaModalBtn = document.getElementById('closeOtaModalBtn');
  const otaModalCheckBtn = document.getElementById('otaModalCheckBtn');
  const otaModalInstallApkBtn = document.getElementById('otaModalInstallApkBtn');
  const otaModalRollbackBtn = document.getElementById('otaModalRollbackBtn');
  const otaReloadBtn = document.getElementById('otaReloadBtn');
  const otaDismissBannerBtn = document.getElementById('otaDismissBannerBtn');
  const apkInstallBannerBtn = document.getElementById('apkInstallBannerBtn');
  const apkDismissBannerBtn = document.getElementById('apkDismissBannerBtn');

  async function refreshOtaModalInfo() {
    try {
      const res = await fetch('/api/ota/status');
      if (res.ok) {
        const info = await res.json();
        const verEl = document.getElementById('otaModalVersion');
        const buildEl = document.getElementById('otaModalBuild');
        const apkBuildEl = document.getElementById('otaModalApkBuild');
        const repoEl = document.getElementById('otaModalRepo');
        const footerVer = document.getElementById('footerVersionBadge');
        const footerBuild = document.getElementById('footerBuildBadge');

        if (info.apk_url) latestKnownApkUrl = info.apk_url;
        if (verEl && info.version) verEl.textContent = `v${info.version}`;
        if (buildEl && info.build) buildEl.textContent = String(info.build);
        if (apkBuildEl) {
          apkBuildEl.textContent = String(info.apk_build || info.build || '—');
        }
        if (repoEl && info.github_repo) repoEl.textContent = info.github_repo;
        if (footerVer && info.version) footerVer.textContent = `v${info.version}`;
        if (footerBuild && info.build) footerBuild.textContent = `Build ${info.build}`;
        const sidebarVer = document.getElementById('sidebarVersionBadge');
        if (sidebarVer && info.version) sidebarVer.textContent = `v${info.version}`;

        if (info.apk_update_available && typeof window.AndroidNative !== 'undefined') {
          window.showApkUpdateBanner(info);
        } else {
          if (otaModalInstallApkBtn) otaModalInstallApkBtn.classList.add('hidden');
          const apkBanner = document.getElementById('apkUpdateBanner');
          if (apkBanner) apkBanner.classList.add('hidden');
        }
      }
    } catch (e) { }
  }

  if (otaModalInstallApkBtn) {
    otaModalInstallApkBtn.addEventListener('click', () => triggerNativeApkInstall());
  }
  if (apkInstallBannerBtn) {
    apkInstallBannerBtn.addEventListener('click', () => triggerNativeApkInstall());
  }
  if (apkDismissBannerBtn) {
    apkDismissBannerBtn.addEventListener('click', () => {
      const b = document.getElementById('apkUpdateBanner');
      if (b) b.classList.add('hidden');
    });
  }

  // Open App Info / Cloud Vault modal when tapping version badge in footer or sidebar (updates alert automatically)
  const applyOtaModalPlatformVisibility = () => {
    const isAndroidApp = typeof window.AndroidNative !== 'undefined';
    const actionsEl = document.getElementById('otaModalActions');
    const msg = document.getElementById('otaModalStatusMsg');
    if (isAndroidApp) {
      if (otaModalCheckBtn) otaModalCheckBtn.classList.remove('hidden');
      if (otaModalRollbackBtn) otaModalRollbackBtn.classList.remove('hidden');
      if (actionsEl) actionsEl.classList.remove('hidden');
      if (msg) {
        msg.classList.remove('hidden');
        msg.textContent = 'Updates check automatically and alert you whenever a new version is ready.';
      }
    } else {
      if (otaModalCheckBtn) otaModalCheckBtn.classList.add('hidden');
      if (otaModalRollbackBtn) otaModalRollbackBtn.classList.add('hidden');
      if (otaModalInstallApkBtn) otaModalInstallApkBtn.classList.add('hidden');
      if (actionsEl) actionsEl.classList.add('hidden');
      if (msg) msg.classList.add('hidden');
    }
  };

  const openAppInfoModal = () => {
    refreshOtaModalInfo();
    refreshCloudSyncUI();
    applyOtaModalPlatformVisibility();
    if (window.TvcModal) window.TvcModal.open(otaModal);
    else if (otaModal) otaModal.classList.remove('hidden');
  };

  const footerVersionBtn = document.getElementById('footerVersionBadge');
  const sidebarVersionBtn = document.getElementById('sidebarVersionBadge');
  if (footerVersionBtn) footerVersionBtn.addEventListener('click', openAppInfoModal);
  if (sidebarVersionBtn) {
    sidebarVersionBtn.classList.add('cursor-pointer', 'hover:text-[#1e293b]');
    sidebarVersionBtn.addEventListener('click', () => {
      closeAppSidebar();
      openAppInfoModal();
    });
  }

  if (window.TvcModal) {
    window.TvcModal.bind(otaModal, closeOtaModalBtn);
  } else {
    const closeOtaModal = () => {
      if (otaModal) otaModal.classList.add('hidden');
    };
    if (closeOtaModalBtn) closeOtaModalBtn.addEventListener('click', closeOtaModal);
    if (otaModal) {
      otaModal.addEventListener('click', (e) => {
        if (e.target === otaModal) closeOtaModal();
      });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && otaModal && !otaModal.classList.contains('hidden')) {
        closeOtaModal();
      }
    });
  }
  applyOtaModalPlatformVisibility();

  if (otaModalCheckBtn) {
    otaModalCheckBtn.addEventListener('click', async () => {
      const msg = document.getElementById('otaModalStatusMsg');
      if (msg) msg.innerHTML = '<span class="text-[#0d6efd] font-semibold"><i class="fa-solid fa-circle-notch fa-spin mr-1"></i> Checking GitHub edge mirror...</span>';

      if (otaCheckTimer) clearTimeout(otaCheckTimer);
      // Hard UI watchdog: no spinner can EVER remain after 4 seconds
      otaCheckTimer = setTimeout(async () => {
        if (msg && msg.innerHTML.includes('fa-spin')) {
          try {
            const st = await (await fetch('/api/ota/status')).json();
            msg.innerHTML = `<span class="text-[#495057] font-semibold"><i class="fa-solid fa-circle-check text-[#198754] mr-1"></i> Up to date (v${escapePaycheckHtml(st.version || '2.10.0')})</span>`;
          } catch (e) {
            msg.innerHTML = `<span class="text-[#6c757d]">Check completed.</span>`;
          }
        }
      }, 4000);

      try {
        if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.checkForUpdates) {
          window.AndroidNative.checkForUpdates(true);
        } else {
          const res = await fetch('/api/ota/check', { method: 'POST' });
          if (res.ok) {
            const data = await res.json();
            if (data.update_available) {
              window.showOtaCheckResult({ update_installed: true, version: data.version });
            } else if (data.up_to_date) {
              window.showOtaCheckResult({ up_to_date: true, version: data.version });
            } else {
              window.showOtaCheckResult({ up_to_date: true });
            }
          } else {
            window.showOtaCheckResult({ error: true, message: `Could not reach server (HTTP ${res.status})` });
          }
        }
      } catch (e) {
        window.showOtaCheckResult({ error: true, message: 'Check failed. Try again.' });
      }
    });
  }

  if (otaModalRollbackBtn) {
    otaModalRollbackBtn.addEventListener('click', async () => {
      if (confirm('Revert all OTA updates and restore the original factory APK assets?')) {
        await fetch('/api/ota/rollback', { method: 'POST' });
      }
    });
  }

  if (otaReloadBtn) {
    otaReloadBtn.addEventListener('click', async () => {
      await fetch('/api/ota/reload', { method: 'POST' });
    });
  }

  if (otaDismissBannerBtn) {
    otaDismissBannerBtn.addEventListener('click', () => {
      const banner = document.getElementById('otaUpdateBanner');
      if (banner) banner.classList.add('hidden');
    });
  }

  // Encrypted Cloud Vault Sync UI (integrated into Installed Version box; hides credentials once connected)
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

  window.onCloudSyncResult = async function (res) {
    const statusMsg = document.getElementById('cloudSyncStatusMsg');
    const btn = document.getElementById('cloudSyncNowBtn');
    if (btn) btn.disabled = false;
    if (statusMsg) statusMsg.classList.remove('hidden');
    if (!res || !res.success) {
      if (statusMsg) {
        statusMsg.innerHTML = `<span class="text-[#dc3545] font-semibold">${escapePaycheckHtml((res && res.error) || 'Cloud Vault sync failed')}</span>`;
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
      await Promise.all([loadWeeks(), loadAuditHistory(), loadPaychecks()]);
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
              if (statusMsg) statusMsg.innerHTML = `<span class="text-[#dc3545] font-semibold">${escapePaycheckHtml(saveRes.error || 'Invalid settings')}</span>`;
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
    versionBadgeEl.addEventListener('click', () => {
      refreshCloudSyncUI();
    });
  }

  // Slide-out Navigation Sidebar (triggered by clicking the TvC logo icon)
  const sidebarToggleBtn = document.getElementById('sidebarToggleBtn');
  const appSidebar = document.getElementById('appSidebar');
  const appSidebarBackdrop = document.getElementById('appSidebarBackdrop');
  const closeSidebarBtn = document.getElementById('closeSidebarBtn');

  function openAppSidebar() {
    if (!isUserLoggedIn || !appSidebar || !appSidebarBackdrop) return;
    appSidebarBackdrop.classList.remove('hidden');
    appSidebar.classList.remove('-translate-x-full');
    appSidebar.classList.add('translate-x-0');
  }

  function closeAppSidebar() {
    if (!appSidebar || !appSidebarBackdrop) return;
    appSidebar.classList.remove('translate-x-0');
    appSidebar.classList.add('-translate-x-full');
    appSidebarBackdrop.classList.add('hidden');
  }

  window._updateSidebarAuthState = function () {
    if (!sidebarToggleBtn) return;
    if (isUserLoggedIn) {
      sidebarToggleBtn.disabled = false;
      sidebarToggleBtn.title = 'Open Menu';
      sidebarToggleBtn.className = 'rounded-lg p-0.5 hover:bg-[#f1f5f9] active:scale-95 transition cursor-pointer focus:outline-none focus:ring-2 focus:ring-[#f59e0b]';
    } else {
      sidebarToggleBtn.disabled = true;
      sidebarToggleBtn.title = 'Sign in to open menu';
      sidebarToggleBtn.className = 'rounded-lg p-0.5 transition cursor-default focus:outline-none';
      closeAppSidebar();
    }
  };
  window._updateSidebarAuthState();

  if (sidebarToggleBtn) {
    sidebarToggleBtn.addEventListener('click', () => {
      if (!isUserLoggedIn) return;
      if (appSidebar && appSidebar.classList.contains('-translate-x-full')) {
        openAppSidebar();
      } else {
        closeAppSidebar();
      }
    });
  }
  if (closeSidebarBtn) closeSidebarBtn.addEventListener('click', closeAppSidebar);
  if (appSidebarBackdrop) appSidebarBackdrop.addEventListener('click', closeAppSidebar);
  document.querySelectorAll('.sidebar-nav-link').forEach((link) => {
    link.addEventListener('click', () => closeAppSidebar());
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && appSidebar && !appSidebar.classList.contains('-translate-x-full')) {
      closeAppSidebar();
    }
  });

  // Refresh version & cloud vault status on initial load
  refreshOtaModalInfo();
  refreshCloudSyncUI();
});

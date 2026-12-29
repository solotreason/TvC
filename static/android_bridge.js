/**
 * Standalone On-Device Android Engine & Bridge for Time Card & Time Off Tracker.
 * Runs 100% on the Android phone without needing a PC or external server:
 * - On-device persistent database (Android local file store + localStorage)
 * - In-browser DOMParser for Time Card Viewer & Time Off Viewer HTML
 * - Hundredths-of-an-hour decimal punch converter & late flag detector
 * - Strict Punch Modification Auditor (Start Time, End Time, Meal/Unpaid minute diffs)
 * - Seamless fetch() interceptor for /api/* endpoints when running on Android
 */
(function () {
  const STORAGE_KEY = 'timecard_ondevice_db_v4';
  let cachedDb = null;

  const isStandaloneAndroid = () => {
    return typeof window.AndroidNative !== 'undefined' || window.location.protocol === 'file:';
  };

  // Sync progress state for /api/status
  const syncState = {
    sync_in_progress: false,
    percent: 0,
    stage: 'Idle',
    message: '',
    requires_login: false,
    new_timecards: [],
    new_audits: [],
    option_day_alerts: [],
    latest_log: null
  };

  let lastLoadedStoreMtime = (
    typeof window.AndroidNative !== 'undefined' &&
    typeof window.AndroidNative.getStoreLastModified === 'function'
  ) ? Number(window.AndroidNative.getStoreLastModified()) || 0 : 0;

  function syncStoreMtimeFromNative() {
    try {
      if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.getStoreLastModified === 'function') {
        const m = Number(window.AndroidNative.getStoreLastModified()) || 0;
        if (m > 0) lastLoadedStoreMtime = m;
      }
    } catch (e) { }
  }

  function getEmptyDatabase() {
    return {
      weeks: [],
      week_details: {},
      timeoff: { profile: { emp_id: '', emp_name: '' }, entitlements: [] },
      audit_logs: [],
      corrections: [],
      paychecks: [],
      latest_log: null
    };
  }

  function loadDatabase() {
    if (cachedDb) {
      // Ensure foreground WebView never diffs against stale memory when TimecardSyncJobService wrote newer data to disk
      try {
        if (typeof window.AndroidNative !== 'undefined'
          && typeof window.AndroidNative.getStoreLastModified === 'function'
          && typeof window.AndroidNative.loadStateJson === 'function') {
          const diskMtime = Number(window.AndroidNative.getStoreLastModified()) || 0;
          if (diskMtime > 0 && diskMtime > lastLoadedStoreMtime) {
            const diskRaw = window.AndroidNative.loadStateJson();
            if (diskRaw && diskRaw.trim()) {
              const diskParsed = JSON.parse(diskRaw);
              if (diskParsed && Array.isArray(diskParsed.weeks)) {
                cachedDb = diskParsed;
                lastLoadedStoreMtime = diskMtime;
              }
            }
          }
        }
      } catch (e) { }
      return cachedDb;
    }
    try {
      let raw = null;
      if (isStandaloneAndroid() && window.AndroidNative.loadStateJson) {
        raw = window.AndroidNative.loadStateJson();
      } else {
        raw = localStorage.getItem(STORAGE_KEY);
      }
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && Array.isArray(parsed.weeks)) {
          const migrated = offloadPaycheckSnapshotsToNative(parsed.paychecks);
          cachedDb = parsed;
          if (migrated) {
            saveDatabase(parsed);
          } else {
            syncStoreMtimeFromNative();
          }
          return cachedDb;
        }
      }
    } catch (e) {
      console.warn('Failed to read on-device store, using empty store:', e);
    }

    const initialDb = getEmptyDatabase();
    if (typeof window.AndroidNative === 'undefined' || !window.AndroidNative.isLoggedIn || window.AndroidNative.isLoggedIn()) {
      saveDatabase(initialDb);
    } else {
      cachedDb = initialDb;
    }
    return initialDb;
  }

  function saveDatabase(dbObj) {
    cachedDb = dbObj;
    try {
      const serialized = JSON.stringify(dbObj);
      if (isStandaloneAndroid() && window.AndroidNative.saveStateJson) {
        // Standalone Android: persist strictly to hardware-encrypted native keystore file
        window.AndroidNative.saveStateJson(serialized);
        syncStoreMtimeFromNative();
      } else {
        localStorage.setItem(STORAGE_KEY, serialized);
      }
    } catch (e) {
      console.error('Failed to save on-device store:', e);
    }
  }

  let cachedArchiveVault = null;

  function loadPermanentArchiveVault() {
    if (cachedArchiveVault) return cachedArchiveVault;
    try {
      let raw = null;
      if (isStandaloneAndroid() && window.AndroidNative.loadArchiveJson) {
        raw = window.AndroidNative.loadArchiveJson();
      } else {
        raw = localStorage.getItem('timecard_archive_vault_permanent');
      }
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && Array.isArray(parsed.archived_weeks)) {
          const migrated = offloadPaycheckSnapshotsToNative(parsed.paychecks);
          cachedArchiveVault = parsed;
          if (migrated) {
            persistPermanentArchiveVault(parsed);
          }
          return parsed;
        }
      }
    } catch (e) { }
    return { archived_weeks: [], week_details: {}, audit_logs: [], corrections: [], paychecks: [] };
  }

  function persistPermanentArchiveVault(archivePayload) {
    cachedArchiveVault = archivePayload;
    const serialized = JSON.stringify(archivePayload);
    if (isStandaloneAndroid() && window.AndroidNative.saveArchiveJson) {
      // Standalone Android: persist strictly to hardware-encrypted native keystore file
      window.AndroidNative.saveArchiveJson(serialized);
    } else {
      try {
        localStorage.setItem('timecard_archive_vault_permanent', serialized);
      } catch (e) { }
    }
    return serialized;
  }

  function parseFloatClean(val, def = 0.0) {
    if (val === null || val === undefined) return def;
    if (typeof val === 'number') return isNaN(val) ? def : val;
    const raw = String(val).trim();
    if (!raw || /^\d{1,2}\/\d{1,2}\/\d{2,4}$/.test(raw) || /^\d{4}-\d{2}-\d{2}$/.test(raw)) return def;
    const m = raw.match(/-?\d[\d,]*(?:\.\d+)?/);
    if (!m) return def;
    const num = parseFloat(m[0].replace(/,/g, ''));
    return isNaN(num) ? def : num;
  }

  // Converts hundredths decimal time ("9.28", "9.35*") -> { val, clock12h, isLate }
  function parseDecimalTime(timeStr) {
    if (!timeStr) return { val: null, clock12h: null, isLate: false };
    const clean = String(timeStr).trim();
    if (!clean || ['N/A', '--', 'null'].includes(clean)) {
      return { val: null, clock12h: null, isLate: false };
    }
    const isLate = clean.includes('*');
    const numericStr = clean.replace(/\*/g, '').trim();
    const val = parseFloat(numericStr);
    if (isNaN(val)) return { val: null, clock12h: null, isLate: false };

    const totalMinutes = Math.round(val * 60);
    const hours24 = Math.floor(totalMinutes / 60) % 24;
    const minutes = totalMinutes % 60;
    const period = hours24 < 12 ? 'AM' : 'PM';
    let displayHour = hours24 % 12;
    if (displayHour === 0) displayHour = 12;

    const clock12h = `${displayHour}:${String(minutes).padStart(2, '0')} ${period}`;
    return { val, clock12h, isLate };
  }

  function extractValidIsoDate(text) {
    if (!text) return '';
    const s = String(text).trim();
    const mIso = s.match(/\b(\d{4})-(\d{2})-(\d{2})\b/);
    if (mIso && parseInt(mIso[1], 10) >= 2000) {
      return `${mIso[1]}-${mIso[2]}-${mIso[3]}`;
    }
    const mUs = s.match(/\b(\d{1,2})\/(\d{1,2})\/(\d{4})\b/);
    if (mUs && parseInt(mUs[3], 10) >= 2000) {
      const mm = String(parseInt(mUs[1], 10)).padStart(2, '0');
      const dd = String(parseInt(mUs[2], 10)).padStart(2, '0');
      return `${mUs[3]}-${mm}-${dd}`;
    }
    return '';
  }

  function resolveValidShiftDate(rawDataDate, rawCellText, weekEndDate, dayName) {
    const fromAttr = extractValidIsoDate(rawDataDate);
    if (fromAttr) return fromAttr;
    const fromCell = extractValidIsoDate(rawCellText);
    if (fromCell) return fromCell;
    const wedIso = extractValidIsoDate(weekEndDate);
    if (wedIso && dayName) {
      const dayMap = { sun: 0, mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6 };
      const targetDow = dayMap[String(dayName).trim().toLowerCase().slice(0, 3)];
      if (targetDow !== undefined) {
        const parts = wedIso.split('-').map(Number);
        const dt = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
        const wedDow = dt.getUTCDay();
        const delta = (wedDow - targetDow + 7) % 7;
        dt.setUTCDate(dt.getUTCDate() - delta);
        const yyyy = dt.getUTCFullYear();
        const mm = String(dt.getUTCMonth() + 1).padStart(2, '0');
        const dd = String(dt.getUTCDate()).padStart(2, '0');
        return `${yyyy}-${mm}-${dd}`;
      }
    }
    return rawDataDate || '';
  }

  // Port of backend/parser.py: Parses Time Card Viewer HTML
  function parseTimecardHtml(htmlContent, selectedWeekEnd = null) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(htmlContent, 'text/html');

    const availableWeeks = [];
    const selectEl = doc.querySelector('.timecard-date-dropdown select');
    let activeWeek = extractValidIsoDate(selectedWeekEnd || '');

    if (selectEl) {
      const options = selectEl.querySelectorAll('option');
      options.forEach(opt => {
        const val = (opt.getAttribute('value') || '').trim();
        const text = (opt.textContent || '').trim();
        const status = text.includes('Pending') ? 'Pending' : 'Final';
        const validVal = extractValidIsoDate(val) || extractValidIsoDate(text);
        if (validVal) {
          availableWeeks.push({
            week_end_date: validVal,
            label: text,
            status: status,
            is_selected: opt.hasAttribute('selected') || (activeWeek === validVal)
          });
        }
      });
      if (!activeWeek && availableWeeks.length > 0) {
        activeWeek = availableWeeks[0].week_end_date;
      }
    }

    if (!activeWeek) activeWeek = 'unknown';

    const grossEl = doc.querySelector('.weekGrossPay');
    const hoursEl = doc.querySelector('.weekTotalHours');
    const updatedEl = doc.querySelector('.timecard-wrapper__lastUpdated span');

    const grossPay = grossEl ? parseFloatClean(grossEl.textContent) : 0.0;
    const totalHours = hoursEl ? parseFloatClean(hoursEl.textContent) : 0.0;
    const lastUpdated = updatedEl ? updatedEl.textContent.trim() : '';

    let weekStatus = 'Pending';
    for (const w of availableWeeks) {
      if (w.week_end_date === activeWeek) {
        weekStatus = w.status;
        break;
      }
    }

    const weekSummary = {
      week_end_date: activeWeek,
      status: weekStatus,
      gross_pay: grossPay,
      total_hours: totalHours,
      last_updated_source: lastUpdated
    };

    const shifts = [];
    const rows = doc.querySelectorAll('.timecard-list-view table tbody tr.timecard-card');
    rows.forEach(tr => {
      const rawDateAttr = (tr.getAttribute('data-date') || '').trim();
      const cells = tr.querySelectorAll('td');
      if (cells.length < 8) return;

      const rawDateText = cells[0].textContent.trim();
      const dayMatch = rawDateText.match(/^([A-Za-z]{3})/);
      const dayName = dayMatch ? dayMatch[1] : '';
      const dateStr = resolveValidShiftDate(rawDateAttr, rawDateText, activeWeek, dayName);

      const payCode = cells[1].textContent.trim();
      const rawStart = cells[2].textContent.trim();
      const rawEnd = cells[3].textContent.trim();
      const rawMeal = cells[4].textContent.trim();
      const rawRate = cells[5].textContent.trim();
      const rawHours = cells[6].textContent.trim();
      const rawGross = cells[7].textContent.trim();

      const startParsed = parseDecimalTime(rawStart);
      const endParsed = parseDecimalTime(rawEnd);
      const mealParsed = parseDecimalTime(rawMeal);

      const shiftItem = {
        week_end_date: activeWeek,
        date: dateStr,
        day_name: dayName,
        pay_code: payCode,
        start_time_dec: startParsed.val,
        start_time_clock: startParsed.clock12h,
        is_late: startParsed.isLate ? 1 : 0,
        end_time_dec: endParsed.val,
        end_time_clock: endParsed.clock12h,
        meal_unpaid_hours: mealParsed.val !== null ? mealParsed.val : 0.0,
        pay_rate: parseFloatClean(rawRate),
        total_hours: parseFloatClean(rawHours),
        gross_pay: parseFloatClean(rawGross),
        details: []
      };

      const accKey = rawDateAttr || dateStr;
      const safeAccKey = accKey ? CSS.escape(accKey) : '';
      const safeDateStr = dateStr ? CSS.escape(dateStr) : '';
      const accTr = (safeAccKey ? (doc.querySelector(`tr.acc${safeAccKey}`) || doc.querySelector(`tr[class*="acc${safeAccKey}"]`)) : null)
        || (safeDateStr && dateStr !== accKey ? (doc.querySelector(`tr.acc${safeDateStr}`) || doc.querySelector(`tr[class*="acc${safeDateStr}"]`)) : null);
      if (accTr) {
        const detailTbody = accTr.querySelector('tbody');
        if (detailTbody) {
          detailTbody.querySelectorAll('tr').forEach(detRow => {
            if (detRow.classList.contains('viewCorrectionRow') || detRow.classList.contains('dailyTotalRow')) {
              return;
            }
            const dCells = detRow.querySelectorAll('td');
            if (dCells.length >= 14) {
              const rateVal = parseFloatClean(dCells[5].textContent);
              if (shiftItem.pay_rate === 0.0 && rateVal > 0) {
                shiftItem.pay_rate = rateVal;
              }
              shiftItem.details.push({
                trans_type: dCells[0].textContent.trim(),
                op_type: dCells[1].textContent.trim(),
                center: dCells[2].textContent.trim(),
                sort: dCells[3].textContent.trim(),
                activity: dCells[4].textContent.trim(),
                rate: rateVal,
                st_hrs: parseFloatClean(dCells[6].textContent),
                st_amt: parseFloatClean(dCells[7].textContent),
                ot_hrs: parseFloatClean(dCells[8].textContent),
                ot_amt: parseFloatClean(dCells[9].textContent),
                dt_hrs: parseFloatClean(dCells[10].textContent),
                dt_amt: parseFloatClean(dCells[11].textContent),
                eq_type: dCells[12].textContent.trim(),
                griev_num: dCells.length > 13 ? dCells[13].textContent.trim() : '',
                flat_amt: dCells.length > 14 ? parseFloatClean(dCells[14].textContent) : 0.0
              });
            }
          });
        }
      }

      shifts.push(shiftItem);
    });

    const corrections = [];
    const corrTbody = doc.querySelector('.viewcorrections-data__data');
    if (corrTbody) {
      corrTbody.querySelectorAll('tr').forEach(cRow => {
        const cCells = cRow.querySelectorAll('td');
        if (cCells.length >= 8) {
          const editorEl = cCells[6].querySelector('.editor-name');
          let rawEditor = (editorEl ? editorEl.textContent : cCells[6].textContent).trim();
          if (rawEditor.toLowerCase() === 'more_vert' || rawEditor.toLowerCase() === 'more vert') {
            rawEditor = '';
          }
          corrections.push({
            timestamp: cCells[0].textContent.trim(),
            card_type: cCells[1].textContent.trim(),
            action: cCells[2].textContent.trim(),
            item: cCells[3].textContent.trim(),
            old_val: cCells[4].textContent.trim(),
            new_val: cCells[5].textContent.trim(),
            edited_by: rawEditor,
            reason_code: cCells[7].textContent.trim()
          });
        }
      });
    }

    return {
      available_weeks: availableWeeks,
      week_summary: weekSummary,
      shifts: shifts,
      corrections: corrections
    };
  }

  // Port of backend/timeoff_parser.py: Parses Time Off Viewer HTML
  function parseTimeoffHtml(htmlContent) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(htmlContent, 'text/html');

    const empIdEl = doc.querySelector('.empId');
    const empNameEl = doc.querySelector('.empName');

    const profile = {
      emp_id: empIdEl ? empIdEl.textContent.trim() : '',
      emp_name: empNameEl ? empNameEl.textContent.trim() : ''
    };

    const entitlements = [];
    const rows = doc.querySelectorAll('.timeoff-list-view table tbody tr');
    rows.forEach(tr => {
      const timeoffType = (tr.getAttribute('data-timeoff-type') || '').trim();
      const cells = tr.querySelectorAll('td');
      if (cells.length >= 4) {
        const title = cells[0].textContent.trim();
        const availStr = cells[1].textContent.trim();
        const timeBasis = cells[2].textContent.trim();
        const earnDate = cells[3].textContent.trim();

        entitlements.push({
          timeoff_type: timeoffType || title.slice(0, 3).toUpperCase(),
          title: title,
          available_time: parseFloatClean(availStr),
          time_basis: timeBasis,
          next_earn_date: (earnDate && earnDate !== 'N/A') ? earnDate : null
        });
      }
    });

    if (entitlements.length === 0) {
      const cards = doc.querySelectorAll('.timeoff-grid-view .timeoff-card');
      cards.forEach(card => {
        const timeoffType = (card.getAttribute('data-timeoff-type') || '').trim();
        const titleEl = card.querySelector('.timeoff-card--header span');
        const title = titleEl ? titleEl.textContent.trim() : timeoffType;
        let availVal = 0.0;
        let timeBasis = 'Hours';
        let earnDate = null;

        card.querySelectorAll('p').forEach(p => {
          const txt = p.textContent || '';
          const spans = p.querySelectorAll('span');
          if (txt.includes('Available Time:') && spans.length >= 2) {
            availVal = parseFloatClean(spans[1].textContent);
          } else if (txt.includes('Time Basis:') && spans.length >= 2) {
            timeBasis = spans[1].textContent.trim();
          }
        });
        const dateEl = card.querySelector('[data-timeoff-date]');
        if (dateEl) earnDate = dateEl.textContent.trim();

        entitlements.push({
          timeoff_type: timeoffType || title.slice(0, 3).toUpperCase(),
          title: title,
          available_time: availVal,
          time_basis: timeBasis,
          next_earn_date: (earnDate && !earnDate.includes('N/A')) ? earnDate : null
        });
      });
    }

    return { profile, entitlements };
  }

  function isExcludedAlertPayCode(payCode, details) {
    const raw = (payCode || '').trim().toUpperCase();
    if (raw.includes('VACATION - EMPLOYEE PREPAID') || (raw.includes('VACATION') && raw.includes('PREPAID'))) {
      return true;
    }
    if (Array.isArray(details)) {
      for (const det of details) {
        const t = `${(det && det.trans_type) || ''} ${(det && det.activity) || ''}`.trim().toUpperCase();
        if (t.includes('VACATION - EMPLOYEE PREPAID') || (t.includes('VACATION') && t.includes('PREPAID'))) {
          return true;
        }
      }
    }
    return false;
  }

  function isOptionDayPayCode(payCode, details) {
    if (isExcludedAlertPayCode(payCode, details)) return false;
    const raw = (payCode || '').trim().toUpperCase();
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
    if (Array.isArray(details)) {
      for (const det of details) {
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

  function isHolidayPayCode(payCode, details) {
    if (isExcludedAlertPayCode(payCode, details)) return false;
    const raw = (payCode || '').trim().toUpperCase();
    if (
      raw.includes('HOLIDAY') ||
      raw.includes('HOL PAY') ||
      raw.includes('PAID HOL') ||
      raw.includes('NON-WORKED HOL') ||
      raw === 'HOL' ||
      raw.startsWith('HOL ')
    ) {
      return true;
    }
    if (Array.isArray(details)) {
      for (const det of details) {
        const t = `${(det && det.trans_type) || ''} ${(det && det.activity) || ''}`.trim().toUpperCase();
        if (
          t.includes('HOLIDAY') ||
          t.includes('HOL PAY') ||
          t.includes('PAID HOL') ||
          t.includes('NON-WORKED HOL') ||
          t === 'HOL' ||
          t.startsWith('HOL ')
        ) {
          return true;
        }
      }
    }
    return false;
  }

  function isShiftCompleted(s) {
    if (!s) return false;
    if (isExcludedAlertPayCode(s.pay_code, s.details)) return false;
    const hasWorkedPunches =
      s.start_time_dec !== null &&
      s.start_time_dec !== undefined &&
      s.end_time_dec !== null &&
      s.end_time_dec !== undefined;
    if (hasWorkedPunches && (s.total_hours || 0) > 0.005) return true;
    // Only alert as UPS Holiday Day Off when it is a non-worked paid holiday (no clock-in/out punches)
    if (
      !hasWorkedPunches &&
      (s.start_time_dec === null || s.start_time_dec === undefined) &&
      (s.end_time_dec === null || s.end_time_dec === undefined) &&
      isHolidayPayCode(s.pay_code, s.details) &&
      ((s.total_hours || 0) > 0.005 || (s.gross_pay || 0) > 0.005)
    ) {
      return true;
    }
    return false;
  }

  // Upserts parsed timecard data & runs Punch Modification Auditor (Start Time, End Time, Meal/Unpaid)
  function upsertParsedWeek(parsedData) {
    const db = loadDatabase();
    const summary = parsedData.week_summary;
    if (!summary || summary.week_end_date === 'unknown') {
      return parsedData.available_weeks || [];
    }

    const weekDate = summary.week_end_date;
    const nowStamp = new Date().toISOString().replace('T', ' ').slice(0, 19);

    // 1. Update weeks list
    const existingWeekIdx = db.weeks.findIndex(w => w.week_end_date === weekDate);
    const weekRecord = {
      week_end_date: weekDate,
      status: summary.status,
      gross_pay: summary.gross_pay,
      total_hours: summary.total_hours,
      last_updated_source: summary.last_updated_source,
      synced_at: nowStamp
    };
    if (existingWeekIdx >= 0) {
      db.weeks[existingWeekIdx] = weekRecord;
    } else {
      db.weeks.push(weekRecord);
    }
    db.weeks.sort((a, b) => b.week_end_date.localeCompare(a.week_end_date));

    // 2. Audit punch modifications & update shifts
    const prevWeekDetail = db.week_details[weekDate] || { shifts: [] };
    const weekAlreadyHadShifts = Array.isArray(prevWeekDetail.shifts) && prevWeekDetail.shifts.length > 0;
    const prevShiftMap = new Map();
    (prevWeekDetail.shifts || []).forEach(s => prevShiftMap.set(s.date, s));

    const updatedShifts = parsedData.shifts.map(newShift => {
      const existing = prevShiftMap.get(newShift.date);
      const shiftAudits = existing && Array.isArray(existing.audit_history) ? [...existing.audit_history] : [];

      const isExcludedNow = isExcludedAlertPayCode(newShift.pay_code, newShift.details);
      const wasCompleteOrOpt = isShiftCompleted(existing) || (
        !!existing && isOptionDayPayCode(existing.pay_code, existing.details)
      );
      const isOptionDayNow = !isExcludedNow && isOptionDayPayCode(newShift.pay_code, newShift.details);
      const isCompleteOrOptNow = !isExcludedNow && (isShiftCompleted(newShift) || isOptionDayNow);

      if (weekAlreadyHadShifts && !wasCompleteOrOpt && isCompleteOrOptNow) {
        if (!Array.isArray(syncState.new_timecards)) syncState.new_timecards = [];
        syncState.new_timecards.push({
          week_end_date: weekDate,
          date: newShift.date,
          day_name: newShift.day_name,
          pay_code: newShift.pay_code || '',
          is_option_day: isOptionDayNow,
          start_time_clock: newShift.start_time_clock,
          end_time_clock: newShift.end_time_clock,
          total_hours: newShift.total_hours || 0.0,
          gross_pay: newShift.gross_pay || 0.0
        });
      }

      if (existing && !isExcludedNow && !isExcludedAlertPayCode(existing.pay_code, existing.details)) {
        if (!Array.isArray(syncState.new_audits)) syncState.new_audits = [];
        // Check 1: Start Time
        const oldStart = existing.start_time_dec;
        const newStart = newShift.start_time_dec;
        if (oldStart !== null && oldStart !== undefined && newStart !== null && newStart !== undefined) {
          if (Math.abs(oldStart - newStart) > 0.005) {
            const oldClock = existing.start_time_clock || oldStart.toFixed(2);
            const newClock = newShift.start_time_clock || newStart.toFixed(2);
            const diffMins = Math.round((newStart - oldStart) * 60);
            const entry = {
              id: Date.now() + Math.floor(Math.random() * 1000),
              week_end_date: weekDate,
              date: newShift.date,
              field_name: 'Start Time',
              old_value: `${oldClock} (${oldStart.toFixed(2)})`,
              new_value: `${newClock} (${newStart.toFixed(2)})`,
              diff_num: diffMins,
              detected_at: nowStamp
            };
            db.audit_logs.unshift(entry);
            shiftAudits.unshift(entry);
            syncState.new_audits.push(entry);
          }
        }

        // Check 2: End Time
        const oldEnd = existing.end_time_dec;
        const newEnd = newShift.end_time_dec;
        if (oldEnd !== null && oldEnd !== undefined && newEnd !== null && newEnd !== undefined) {
          if (Math.abs(oldEnd - newEnd) > 0.005) {
            const oldClock = existing.end_time_clock || oldEnd.toFixed(2);
            const newClock = newShift.end_time_clock || newEnd.toFixed(2);
            const diffMins = Math.round((newEnd - oldEnd) * 60);
            const entry = {
              id: Date.now() + Math.floor(Math.random() * 1000),
              week_end_date: weekDate,
              date: newShift.date,
              field_name: 'End Time',
              old_value: `${oldClock} (${oldEnd.toFixed(2)})`,
              new_value: `${newClock} (${newEnd.toFixed(2)})`,
              diff_num: diffMins,
              detected_at: nowStamp
            };
            db.audit_logs.unshift(entry);
            shiftAudits.unshift(entry);
            syncState.new_audits.push(entry);
          }
        }

        // Check 3: Meal/Unpaid (only when both old and new records are completed shifts, not clock-in-only to completed transition)
        const oldMeal = existing.meal_unpaid_hours || 0.0;
        const newMeal = newShift.meal_unpaid_hours || 0.0;
        if (oldStart !== null && oldStart !== undefined && newStart !== null && newStart !== undefined &&
          oldEnd !== null && oldEnd !== undefined && newEnd !== null && newEnd !== undefined) {
          if (Math.abs(oldMeal - newMeal) > 0.005) {
            const diffMins = Math.round((newMeal - oldMeal) * 60);
            const entry = {
              id: Date.now() + Math.floor(Math.random() * 1000),
              week_end_date: weekDate,
              date: newShift.date,
              field_name: 'Meal/Unpaid',
              old_value: `${oldMeal.toFixed(2)}h (${Math.round(oldMeal * 60)}m)`,
              new_value: `${newMeal.toFixed(2)}h (${Math.round(newMeal * 60)}m)`,
              diff_num: diffMins,
              detected_at: nowStamp
            };
            db.audit_logs.unshift(entry);
            shiftAudits.unshift(entry);
            syncState.new_audits.push(entry);
          }
        }

        // Check 4: Pay Code modification on an already-active shift (e.g. PAY ACTUAL -> SICK / GUARANTEE)
        const inactiveCodes = new Set(['', 'NO WORK', 'NO CARD', 'PENDING']);
        const oldCode = String(existing.pay_code || '').trim();
        const newCode = String(newShift.pay_code || '').trim();
        const oldHadWork = (existing.start_time_dec !== null && existing.start_time_dec !== undefined) || (Number(existing.total_hours) || 0) > 0;
        const newHasWork = (newShift.start_time_dec !== null && newShift.start_time_dec !== undefined) || (Number(newShift.total_hours) || 0) > 0;
        if (oldHadWork && newHasWork
          && !inactiveCodes.has(oldCode.toUpperCase())
          && !inactiveCodes.has(newCode.toUpperCase())
          && oldCode.toUpperCase() !== newCode.toUpperCase()) {
          const entry = {
            id: Date.now() + Math.floor(Math.random() * 1000),
            week_end_date: weekDate,
            date: newShift.date,
            field_name: 'Pay Code',
            old_value: oldCode,
            new_value: newCode,
            diff_num: 0,
            detected_at: nowStamp
          };
          db.audit_logs.unshift(entry);
          shiftAudits.unshift(entry);
          syncState.new_audits.push(entry);
        }
      }

      newShift.audit_history = shiftAudits;
      return newShift;
    });

    db.week_details[weekDate] = {
      ...weekRecord,
      shifts: updatedShifts
    };

    // 3. Deduplicate and store corrections (upgrading empty/more_vert editor names when revealed)
    if (!Array.isArray(db.corrections)) db.corrections = [];
    const corrIndexByKey = new Map();
    db.corrections.forEach((c, idx) => {
      corrIndexByKey.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, idx);
    });
    (parsedData.corrections || []).forEach(c => {
      const ed = String(c.edited_by || '').trim();
      const cleanEd = (ed.toLowerCase() === 'more_vert' || ed.toLowerCase() === 'more vert') ? '' : ed;
      const cleanCorr = { ...c, edited_by: cleanEd };
      const k = `${cleanCorr.timestamp}|${cleanCorr.item}|${cleanCorr.old_val}|${cleanCorr.new_val}`;
      if (!corrIndexByKey.has(k)) {
        corrIndexByKey.set(k, -1);
        db.corrections.unshift(cleanCorr);
      } else {
        const idx = corrIndexByKey.get(k);
        if (idx >= 0 && db.corrections[idx]) {
          const prevEd = String(db.corrections[idx].edited_by || '').trim();
          if (cleanEd && (!prevEd || prevEd.toLowerCase() === 'more_vert' || prevEd.toLowerCase() === 'more vert')) {
            db.corrections[idx].edited_by = cleanEd;
          }
        }
      }
    });

    saveDatabase(db);

    // Persist monthly archived weeks (prior months, finalized weeks, and weeks > 8)
    const newestMonth = db.weeks.length > 0 ? (db.weeks[0].week_end_date || '').slice(0, 7) : '';
    const archivedWeeks = db.weeks.filter((w, idx) =>
      idx >= 8 ||
      (w.week_end_date || '').slice(0, 7) < newestMonth ||
      (w.status !== 'Pending' && db.weeks.length > 1)
    );
    if (archivedWeeks.length > 0 || (db.audit_logs && db.audit_logs.length > 0) || (db.corrections && db.corrections.length > 0)) {
      try {
        const vault = loadPermanentArchiveVault();
        // Merge week details
        const weekDetails = Object.assign({}, vault.week_details || {});
        archivedWeeks.forEach(w => {
          if (db.week_details && db.week_details[w.week_end_date]) {
            weekDetails[w.week_end_date] = db.week_details[w.week_end_date];
          }
        });

        // Merge audit logs
        const auditMap = new Map();
        (vault.audit_logs || []).forEach(a => auditMap.set(`${a.week_end_date}|${a.date}|${a.field_name}|${a.old_value}|${a.new_value}`, a));
        (db.audit_logs || []).forEach(a => auditMap.set(`${a.week_end_date}|${a.date}|${a.field_name}|${a.old_value}|${a.new_value}`, a));

        // Merge corrections
        const corrMap = new Map();
        (vault.corrections || []).forEach(c => corrMap.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, c));
        (db.corrections || []).forEach(c => corrMap.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, c));

        // Merge archived weeks
        const weeksMap = new Map();
        (vault.archived_weeks || []).forEach(w => weeksMap.set(w.week_end_date, w));
        archivedWeeks.forEach(w => weeksMap.set(w.week_end_date, w));

        const archivePayload = {
          emp_id: (db.timeoff && db.timeoff.profile && db.timeoff.profile.emp_id) || vault.emp_id || '',
          archived_weeks: Array.from(weeksMap.values()).sort((a, b) => b.week_end_date.localeCompare(a.week_end_date)),
          week_details: weekDetails,
          audit_logs: Array.from(auditMap.values()),
          corrections: Array.from(corrMap.values()),
          paychecks: mergePaycheckLists(vault.paychecks || [], db.paychecks || [])
        };
        const serializedArchive = persistPermanentArchiveVault(archivePayload);

        // On non-Android Web/PWA, also sync with server MongoDB cloud vault endpoint
        if (!isStandaloneAndroid()) {
          try {
            fetch('/api/archive/sync', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: serializedArchive
            }).catch(() => { });
          } catch (e) { }
        }
      } catch (e) { }
    }

    return parsedData.available_weeks || [];
  }

  function upsertParsedTimeoff(parsedTimeoff) {
    const db = loadDatabase();
    if (!db.timeoff) {
      db.timeoff = { profile: { emp_id: '', emp_name: '' }, entitlements: [] };
    }
    const prevEntitlements = Array.isArray(db.timeoff.entitlements) ? db.timeoff.entitlements : [];
    const prevByType = new Map();
    prevEntitlements.forEach(item => {
      if (item && item.timeoff_type) {
        prevByType.set(String(item.timeoff_type).trim().toUpperCase(), item);
      }
    });

    if (parsedTimeoff.profile && parsedTimeoff.profile.emp_id) {
      db.timeoff.profile = parsedTimeoff.profile;
    }
    if (parsedTimeoff.entitlements && parsedTimeoff.entitlements.length > 0) {
      if (prevByType.size > 0) {
        parsedTimeoff.entitlements.forEach(newItem => {
          const tType = String((newItem && newItem.timeoff_type) || '').trim().toUpperCase();
          const title = String((newItem && newItem.title) || '').trim();
          const isOpt = tType === 'OPT' || tType === 'OPW' || title.toUpperCase().includes('OPTION');
          const prev = prevByType.get(tType);
          if (prev && isOpt) {
            const oldAvail = Number(prev.available_time) || 0.0;
            const newAvail = Number(newItem.available_time) || 0.0;
            if (oldAvail > newAvail + 0.005) {
              if (!Array.isArray(syncState.option_day_alerts)) syncState.option_day_alerts = [];
              syncState.option_day_alerts.push({
                is_option_day: true,
                from_entitlement_bank: true,
                timeoff_type: tType,
                title: title || 'Option Day',
                old_available: oldAvail,
                new_available: newAvail,
                used_amount: Number((oldAvail - newAvail).toFixed(2)),
                time_basis: newItem.time_basis || prev.time_basis || 'Days'
              });
            }
          }
        });
      }
      db.timeoff.entitlements = parsedTimeoff.entitlements;
    }
    saveDatabase(db);
  }

  // ---- Dayforce Paycheck Parser, Vault Merge & Reconciliation (Parity with backend/paycheck_parser.py) ----
  function normalizeDayforceDate(rawDate) {
    const cleaned = String(rawDate || '').trim();
    if (!cleaned) return '';
    const mIso = cleaned.match(/(\d{4})-(\d{2})-(\d{2})/);
    if (mIso) return `${mIso[1]}-${mIso[2]}-${mIso[3]}`;
    const mUs = cleaned.match(/(\d{1,2})\/(\d{1,2})\/(\d{4})/);
    if (mUs) {
      const mm = String(parseInt(mUs[1], 10)).padStart(2, '0');
      const dd = String(parseInt(mUs[2], 10)).padStart(2, '0');
      return `${mUs[3]}-${mm}-${dd}`;
    }
    return cleaned;
  }

  function extractStatementId(label, payDate, checkType, netPay) {
    const m = String(label || '').match(/-\s*([0-9]{4,})\b/);
    if (m) return m[1];
    const mAny = String(label || '').match(/\b([0-9]{6,})\b/);
    if (mAny) return mAny[1];
    const seed = `${payDate}|${String(checkType || 'NORMAL').toUpperCase()}|${Number(netPay || 0).toFixed(2)}`;
    let h = 0;
    for (let i = 0; i < seed.length; i++) {
      h = ((h << 5) - h) + seed.charCodeAt(i);
      h |= 0;
    }
    return 'DF-' + Math.abs(h).toString(16).padStart(8, '0');
  }

  function parseDayforceEarningsHtml(htmlContent) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(htmlContent || '', 'text/html');
    const grid = doc.getElementById('dgrid_0') || doc;
    let rows = grid.querySelectorAll('.dgrid-row');
    if (!rows || rows.length === 0) {
      rows = grid.querySelectorAll('table.dgrid-row-table tr');
    }
    const paychecks = [];
    const seen = new Set();

    rows.forEach(row => {
      const payDateEl = row.querySelector('.field-PayDateDisplay');
      const netPayEl = row.querySelector('.field-NetPayDisplay');
      const typeEl = row.querySelector('.field-CheckType');
      const labelEl = row.querySelector('.field-CollapsableLabel button.linkButtonClass, .field-CollapsableLabel');

      const rawPayDate = payDateEl ? payDateEl.textContent.trim() : '';
      if (!rawPayDate || !/\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d{2}-\d{2}/.test(rawPayDate)) return;

      const payDate = normalizeDayforceDate(rawPayDate);
      const checkType = (typeEl ? typeEl.textContent.trim() : 'Normal') || 'Normal';
      const netPay = Number(parseFloatClean(netPayEl ? netPayEl.textContent : '0').toFixed(2));
      const rawLabel = labelEl ? labelEl.textContent.trim() : '';
      const stmtId = extractStatementId(rawLabel, payDate, checkType, netPay);
      if (seen.has(stmtId)) return;
      seen.add(stmtId);

      paychecks.push({
        statement_id: stmtId,
        pay_date: payDate,
        pay_period: '',
        check_type: checkType,
        gross_pay: 0.0,
        pre_tax_deductions: 0.0,
        taxes: 0.0,
        deductions: 0.0,
        net_pay: netPay,
        total_hours: 0.0,
        ytd_gross: 0.0,
        ytd_net: 0.0,
        details: {}
      });
    });

    paychecks.sort((a, b) => (b.pay_date + '|' + b.statement_id).localeCompare(a.pay_date + '|' + a.statement_id));
    return paychecks;
  }

  function isPlausiblePayDate(dateStr) {
    const s = String(dateStr || '').trim();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
    const yr = parseInt(s.slice(0, 4), 10);
    return yr >= 2000 && yr <= 2100;
  }

  function parseDayforceStatementDetailHtml(htmlContent, fallbackId, fallbackPayDate, fallbackCheckType) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(htmlContent || '', 'text/html');

    let payPeriod = '';
    let payDate = '';
    let payFrequency = '';
    let overviewNet = 0.0;

    doc.querySelectorAll('.overview-title').forEach(titleEl => {
      const label = (titleEl.textContent || '').trim().toLowerCase();
      const parent = titleEl.parentElement;
      if (!parent) return;
      const fullTxt = (parent.textContent || '').replace(/\s+/g, ' ').trim();
      const val = fullTxt.replace((titleEl.textContent || '').trim(), '').replace(/^[\s|:-]+/, '').trim();
      if (label === 'pay period' && val && val !== '-' && val !== '0') payPeriod = val;
      else if (label === 'pay date' && val) {
        const cand = normalizeDayforceDate(val);
        if (isPlausiblePayDate(cand)) payDate = cand;
      }
      else if (label === 'pay frequency' && val && val !== '-' && val !== '0') payFrequency = val;
      else if (label === 'net pay') {
        const mAmt = fullTxt.match(/-?\$[\d,]+\.\d{2}/);
        if (mAmt) overviewNet = parseFloatClean(mAmt[0]);
      }
    });

    let grossPay = 0.0, preTax = 0.0, taxes = 0.0, postTax = 0.0, netPay = overviewNet;
    let totalHours = 0.0, ytdGross = 0.0, ytdNet = 0.0, ytdTaxes = 0.0, ytdDeductions = 0.0;
    let deductionsSeen = 0;

    doc.querySelectorAll('table.breakdown tr').forEach(tr => {
      if (tr.querySelector('table')) return;
      const th = tr.querySelector('th');
      if (!th) return;
      const rowLabel = (th.textContent || '').trim().toLowerCase();
      const numCells = Array.from(tr.querySelectorAll('td.number')).map(td => (td.textContent || '').trim());
      if (numCells.length === 0) return;
      const curVal = numCells[0] ? parseFloatClean(numCells[0]) : 0.0;
      const ytdVal = numCells.length >= 2 && numCells[1] ? parseFloatClean(numCells[1]) : 0.0;

      if (rowLabel === 'earnings') {
        if (curVal > 0 || grossPay === 0.0) grossPay = curVal;
        if (ytdVal > 0 || ytdGross === 0.0) ytdGross = ytdVal;
      } else if (rowLabel === 'pre-tax deductions') {
        if (curVal !== 0 || preTax === 0.0) preTax = Math.abs(curVal);
      } else if (rowLabel === 'taxes') {
        if (curVal !== 0 || taxes === 0.0) taxes = Math.abs(curVal);
        if (ytdVal !== 0 || ytdTaxes === 0.0) ytdTaxes = Math.abs(ytdVal);
      } else if (rowLabel === 'deductions') {
        deductionsSeen += 1;
        if (th.classList.contains('borderBottomThick') || deductionsSeen >= 2) {
          if (curVal !== 0 || postTax === 0.0) postTax = Math.abs(curVal);
          if (ytdVal !== 0 || ytdDeductions === 0.0) ytdDeductions = Math.abs(ytdVal);
        } else if (postTax === 0.0 && curVal !== 0) {
          postTax = Math.abs(curVal);
        }
      } else if (rowLabel === 'net pay') {
        if (curVal !== 0 || netPay === 0.0) netPay = curVal;
        if (ytdVal !== 0 || ytdNet === 0.0) ytdNet = ytdVal;
      } else if (rowLabel === 'hours') {
        if ((curVal > 0 && curVal <= 200) || totalHours === 0.0) {
          totalHours = (curVal >= 0 && curVal <= 200) ? curVal : totalHours;
        }
      }
    });

    const earningLines = [];
    doc.querySelectorAll('table').forEach(tbl => {
      if (tbl.querySelector('table')) return;
      const headers = Array.from(tbl.querySelectorAll('th')).map(th => (th.textContent || '').trim().toLowerCase());
      if (headers.includes('earning details') && headers.includes('amount')) {
        tbl.querySelectorAll('tr').forEach(tr => {
          if (tr.classList.contains('k-grid-norecords') || tr.querySelector('table')) return;
          const tds = Array.from(tr.querySelectorAll('td')).map(td => (td.textContent || '').trim());
          if (tds.length >= 4 && tds[0]) {
            const descLower = tds[0].toLowerCase();
            if (descLower === 'total' || descLower === 'totals') return;
            const lineHrs = parseFloatClean(tds[1]);
            earningLines.push({
              description: tds[0],
              hours: (lineHrs >= 0 && lineHrs <= 200) ? lineHrs : 0.0,
              rate: parseFloatClean(tds[2]),
              amount: parseFloatClean(tds[3])
            });
          }
        });
      }
    });

    const normFallbackDate = fallbackPayDate ? normalizeDayforceDate(fallbackPayDate) : '';
    if (isPlausiblePayDate(normFallbackDate)) {
      // Always trust the #dgrid_0 row Pay Date over Dayforce's Summary tab (which emits 12/31/1969 on PDF-only checks)
      payDate = normFallbackDate;
    } else if (!isPlausiblePayDate(payDate) && normFallbackDate) {
      payDate = normFallbackDate;
    }
    if (!payDate && grossPay === 0.0 && netPay === 0.0) return null;
    if (totalHours <= 0.0 && earningLines.length > 0) {
      totalHours = Number(earningLines.reduce((acc, item) => acc + (item.hours || 0), 0).toFixed(2));
    }

    const stmtId = fallbackId || extractStatementId('', payDate, fallbackCheckType || 'Normal', netPay);
    return {
      statement_id: stmtId,
      pay_date: payDate,
      pay_period: payPeriod,
      check_type: fallbackCheckType || 'Normal',
      gross_pay: Number(grossPay.toFixed(2)),
      pre_tax_deductions: Number(preTax.toFixed(2)),
      taxes: Number(taxes.toFixed(2)),
      deductions: Number(postTax.toFixed(2)),
      net_pay: Number(netPay.toFixed(2)),
      total_hours: Number(totalHours.toFixed(2)),
      ytd_gross: Number(ytdGross.toFixed(2)),
      ytd_net: Number(ytdNet.toFixed(2)),
      details: {
        pay_frequency: payFrequency,
        ytd_taxes: Number(ytdTaxes.toFixed(2)),
        ytd_deductions: Number(ytdDeductions.toFixed(2)),
        earning_lines: earningLines
      }
    };
  }

  function parseLegacyPaycheckDetailsHtml(htmlContent) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(htmlContent || '', 'text/html');
    const adviceNodes = doc.querySelectorAll('#adviceNoLit, span[id="adviceNoLit"]');
    const payDtNodes = doc.querySelectorAll('#adviceDt, span[id="adviceDt"]');
    const begNodes = doc.querySelectorAll('#periodBegin, span[id="periodBegin"]');
    const endNodes = doc.querySelectorAll('#periodEnd, span[id="periodEnd"]');
    const earnedNodes = doc.querySelectorAll('#totEarned, span[id="totEarned"]');
    const taxesNodes = doc.querySelectorAll('#totTaxes, span[id="totTaxes"]');
    const dedNodes = doc.querySelectorAll('#totDeducted, span[id="totDeducted"]');
    const netNodes = doc.querySelectorAll('#netAmount, span[id="netAmount"]');
    const preNodes = doc.querySelectorAll('span[textmode="multiline"]');

    const count = Math.max(adviceNodes.length, netNodes.length);
    const results = [];
    const seen = new Set();
    const txt = (nodes, idx) => (idx < nodes.length ? (nodes[idx].textContent || '').trim() : '');

    for (let i = 0; i < count; i++) {
      let stmtId = txt(adviceNodes, i);
      const payDate = normalizeDayforceDate(txt(payDtNodes, i));
      const pBeg = txt(begNodes, i);
      const pEnd = txt(endNodes, i);
      const payPeriod = (pBeg || pEnd) ? `${pBeg} - ${pEnd}`.replace(/^[\s-]+|[\s-]+$/g, '') : '';
      const grossPay = parseFloatClean(txt(earnedNodes, i));
      const taxes = Math.abs(parseFloatClean(txt(taxesNodes, i)));
      const deductions = Math.abs(parseFloatClean(txt(dedNodes, i)));
      const netPay = parseFloatClean(txt(netNodes, i));

      const rawPre = i < preNodes.length ? (preNodes[i].textContent || '') : '';
      let totalHours = 0.0;
      let ytdGross = 0.0;
      const earningLines = [];

      if (rawPre) {
        const mHrs = rawPre.match(/TOTAL\s+HOURS\s+WORKED\s+([\d,]+\.\d+)/i);
        if (mHrs) totalHours = parseFloatClean(mHrs[1]);
        const mYtd = rawPre.match(/Y-T-D\s+TOTALS\s+[\d,]+\.\d+\s+([\d,]+\.\d+)/i);
        if (mYtd) ytdGross = parseFloatClean(mYtd[1]);
        rawPre.split(/\r?\n/).forEach(line => {
          const mEarn = line.match(/^\s*-\s+([A-Z][A-Z0-9 /.-]{1,18}?)\s+([\d.]+)\s+([\d.]+)\s+([\d,]+\.\d{2})\b/);
          if (mEarn) {
            const desc = mEarn[1].trim();
            const upper = desc.toUpperCase();
            if (!['CURRENT TOTALS', 'Y-T-D TOTALS', 'TOTAL HOURS WORKED'].includes(upper)) {
              earningLines.push({
                description: desc,
                rate: parseFloatClean(mEarn[2]),
                hours: parseFloatClean(mEarn[3]),
                amount: parseFloatClean(mEarn[4])
              });
            }
          }
        });
      }

      if (!stmtId) stmtId = extractStatementId('', payDate, 'Normal', netPay);
      if (!payDate || seen.has(stmtId)) continue;
      seen.add(stmtId);

      results.push({
        statement_id: stmtId,
        pay_date: payDate,
        pay_period: payPeriod,
        check_type: 'Normal',
        gross_pay: Number(grossPay.toFixed(2)),
        pre_tax_deductions: 0.0,
        taxes: Number(taxes.toFixed(2)),
        deductions: Number(deductions.toFixed(2)),
        net_pay: Number(netPay.toFixed(2)),
        total_hours: Number(totalHours.toFixed(2)),
        ytd_gross: Number(ytdGross.toFixed(2)),
        ytd_net: 0.0,
        details: {
          source: 'legacy_vpaychk',
          earning_lines: earningLines,
          statement_text: rawPre.trim()
        }
      });
    }
    return results;
  }

  function mergePaycheckRecord(existing, incoming) {
    const base = existing && typeof existing === 'object' ? existing : {};
    const inc = incoming && typeof incoming === 'object' ? incoming : {};
    const baseDet = base.details && typeof base.details === 'object' ? base.details : {};
    const incDet = inc.details && typeof inc.details === 'object' ? inc.details : {};
    const mergedDet = Object.assign({}, baseDet);
    Object.keys(incDet).forEach(k => {
      const v = incDet[k];
      if ((Array.isArray(v) ? v.length > 0 : Boolean(v)) || !(k in mergedDet)) {
        mergedDet[k] = v;
      }
    });
    const pickNum = (field) => {
      const iv = Number(inc[field]) || 0.0;
      const bv = Number(base[field]) || 0.0;
      return Math.abs(iv) > 0.0001 ? Number(iv.toFixed(2)) : Number(bv.toFixed(2));
    };
    const pickStr = (field, def = '') => {
      const iv = String(inc[field] || '').trim();
      const bv = String(base[field] || '').trim();
      return iv || bv || def;
    };
    const pickPayDate = () => {
      const iv = normalizeDayforceDate(inc.pay_date || '');
      const bv = normalizeDayforceDate(base.pay_date || '');
      if (isPlausiblePayDate(iv)) return iv;
      if (isPlausiblePayDate(bv)) return bv;
      return iv || bv || '';
    };
    const pickPayPeriod = () => {
      const iv = String(inc.pay_period || '').trim();
      const bv = String(base.pay_period || '').trim();
      const cleanI = (iv && iv !== '0' && iv !== '-') ? iv : '';
      const cleanB = (bv && bv !== '0' && bv !== '-') ? bv : '';
      return cleanI || cleanB || '';
    };
    const pickHours = () => {
      const iv = Number(inc.total_hours) || 0.0;
      const bv = Number(base.total_hours) || 0.0;
      const validI = (iv > 0.0001 && iv <= 200) ? Number(iv.toFixed(2)) : 0.0;
      const validB = (bv > 0.0001 && bv <= 200) ? Number(bv.toFixed(2)) : 0.0;
      return validI || validB;
    };
    return {
      statement_id: pickStr('statement_id'),
      pay_date: pickPayDate(),
      pay_period: pickPayPeriod(),
      check_type: pickStr('check_type', 'Normal'),
      gross_pay: pickNum('gross_pay'),
      pre_tax_deductions: pickNum('pre_tax_deductions'),
      taxes: pickNum('taxes'),
      deductions: pickNum('deductions'),
      net_pay: pickNum('net_pay'),
      total_hours: pickHours(),
      ytd_gross: pickNum('ytd_gross'),
      ytd_net: pickNum('ytd_net'),
      details: mergedDet,
      synced_at: pickStr('synced_at')
    };
  }

  function mergePaycheckLists(listA, listB) {
    const map = new Map();
    (listA || []).concat(listB || []).forEach(p => {
      if (p && p.statement_id) {
        const sid = String(p.statement_id);
        map.set(sid, mergePaycheckRecord(map.get(sid), p));
      }
    });
    // Deduplicate synthetic DF-* fallback IDs when a real numeric statement_id exists for the same pay_date + check_type + net_pay
    const byFingerprint = new Map();
    Array.from(map.values()).forEach(p => {
      const fp = `${p.pay_date || ''}|${String(p.check_type || 'Normal').toLowerCase()}|${Number(p.net_pay || 0).toFixed(2)}`;
      const isSynthetic = String(p.statement_id || '').startsWith('DF-');
      if (!byFingerprint.has(fp)) {
        byFingerprint.set(fp, p);
      } else {
        const prev = byFingerprint.get(fp);
        const prevSynthetic = String(prev.statement_id || '').startsWith('DF-');
        if (prevSynthetic && !isSynthetic) {
          byFingerprint.set(fp, mergePaycheckRecord(prev, p));
        } else if (!prevSynthetic && isSynthetic) {
          byFingerprint.set(fp, mergePaycheckRecord(p, prev));
        } else {
          // Different real statement IDs on the same date (e.g. bonus/adjustment) — keep both
          byFingerprint.set(fp + '|' + p.statement_id, p);
        }
      }
    });
    return Array.from(byFingerprint.values()).sort((a, b) => (b.pay_date + '|' + b.statement_id).localeCompare(a.pay_date + '|' + a.statement_id));
  }

  function offloadPaycheckSnapshotsToNative(paychecksList) {
    if (!Array.isArray(paychecksList) || paychecksList.length === 0) return false;
    const canSave = typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.savePaycheckSnapshot === 'function';
    if (!canSave) return false;
    let changed = false;
    // Fast path: only offload paychecks that still have an inline base64 statement_image.
    // Never run hundreds of synchronous JNI file-stat calls on app startup!
    paychecksList.forEach(p => {
      if (!p || !p.statement_id || !p.details || typeof p.details !== 'object') return;
      if (typeof p.details.statement_image === 'string' && p.details.statement_image.startsWith('data:image/')) {
        const sid = String(p.statement_id);
        try {
          if (window.AndroidNative.savePaycheckSnapshot(sid, p.details.statement_image)) {
            p.details.has_snapshot = true;
            delete p.details.statement_image;
            changed = true;
          }
        } catch (e) { }
      }
    });
    return changed;
  }

  function paycheckHasSnapshot(p) {
    if (!p || !p.details) return false;
    if (p.details.has_snapshot === true) return true;
    if (typeof p.details.statement_image === 'string' && p.details.statement_image.startsWith('data:image/')) return true;
    // Skip JNI file check for 2020-2025 legacy paychecks (they use monospace statement_text)
    if (p.details.source === 'legacy_vpaychk' || p.details.statement_text || String(p.pay_date || '').slice(0, 4) < '2026') {
      return false;
    }
    if (p.statement_id && typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.hasPaycheckSnapshot === 'function') {
      try { return !!window.AndroidNative.hasPaycheckSnapshot(String(p.statement_id)); } catch (e) { }
    }
    return false;
  }

  function upsertPaychecks(paychecksList) {
    if (!Array.isArray(paychecksList) || paychecksList.length === 0) return 0;
    const db = loadDatabase();
    const nowStamp = new Date().toISOString().replace('T', ' ').slice(0, 19);
    const stamped = paychecksList.map(p => Object.assign({}, p, { synced_at: nowStamp }));
    offloadPaycheckSnapshotsToNative(stamped);
    db.paychecks = mergePaycheckLists(db.paychecks || [], stamped);
    offloadPaycheckSnapshotsToNative(db.paychecks);
    saveDatabase(db);

    // Persist paychecks in permanent archive vault so they survive logout
    try {
      const vault = loadPermanentArchiveVault();
      const mergedPaychecks = mergePaycheckLists(vault.paychecks || [], db.paychecks || []);
      const archivePayload = {
        emp_id: (db.timeoff && db.timeoff.profile && db.timeoff.profile.emp_id) || vault.emp_id || '',
        archived_weeks: vault.archived_weeks || [],
        week_details: vault.week_details || {},
        audit_logs: vault.audit_logs || [],
        corrections: vault.corrections || [],
        paychecks: mergedPaychecks
      };
      persistPermanentArchiveVault(archivePayload);
    } catch (e) { }
    return db.paychecks.length;
  }

  function parseIsoDateMs(dateStr) {
    const norm = normalizeDayforceDate(dateStr);
    const m = norm.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return null;
    return Date.UTC(parseInt(m[1], 10), parseInt(m[2], 10) - 1, parseInt(m[3], 10));
  }

  function reconcilePaychecksWithWeeks(paychecks, weeks) {
    const weeksByDate = new Map();
    const parsedWeeks = [];
    (weeks || []).forEach(w => {
      if (!w || !w.week_end_date) return;
      weeksByDate.set(w.week_end_date, w);
      const ms = parseIsoDateMs(w.week_end_date);
      if (ms !== null) parsedWeeks.push({ ms, week: w });
    });

    return (paychecks || []).map(rawP => {
      const p = Object.assign({}, rawP);
      let matched = null;
      const isNormal = String(p.check_type || 'Normal').trim().toLowerCase() === 'normal';

      if (p.pay_period) {
        const matches = String(p.pay_period).match(/(\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d{2}-\d{2})/g);
        if (matches && matches.length > 0) {
          const endIso = normalizeDayforceDate(matches[matches.length - 1]);
          if (weeksByDate.has(endIso)) matched = weeksByDate.get(endIso);
        }
      }

      if (!matched && isNormal) {
        const payMs = parseIsoDateMs(p.pay_date);
        if (payMs !== null) {
          let bestDelta = null;
          parsedWeeks.forEach(item => {
            const deltaDays = Math.round((payMs - item.ms) / 86400000);
            if (deltaDays >= 0 && deltaDays <= 9) {
              if (bestDelta === null || deltaDays < bestDelta) {
                bestDelta = deltaDays;
                matched = item.week;
              }
            }
          });
        }
      }

      if (matched) {
        const tcGross = Number((Number(matched.gross_pay) || 0).toFixed(2));
        const tcHours = Number((Number(matched.total_hours) || 0).toFixed(2));
        const pcGross = Number((Number(p.gross_pay) || 0).toFixed(2));
        const pcHours = Number((Number(p.total_hours) || 0).toFixed(2));
        p.matched_week_end = matched.week_end_date;
        p.timecard_gross = tcGross;
        p.timecard_hours = tcHours;
        if (pcGross > 0.005) {
          const grossDiff = Number((pcGross - tcGross).toFixed(2));
          p.gross_diff = grossDiff;
          p.hours_diff = pcHours > 0.005 ? Number((pcHours - tcHours).toFixed(2)) : null;
          p.reconcile_status = Math.abs(grossDiff) <= 1.0 ? 'matched' : 'discrepancy';
        } else {
          p.gross_diff = null;
          p.hours_diff = null;
          p.reconcile_status = 'summary_only';
        }
      } else {
        p.matched_week_end = null;
        p.timecard_gross = null;
        p.timecard_hours = null;
        p.gross_diff = null;
        p.hours_diff = null;
        p.reconcile_status = 'unmatched';
      }
      return p;
    });
  }

  // Expose callbacks for Android MainActivity WebView scraper & closed-app TimecardSyncJobService
  window.TimecardBridge = {
    ingestWeekHtml: function (rawHtml, selectedWeekEnd) {
      try {
        const parsed = parseTimecardHtml(rawHtml, selectedWeekEnd || null);
        const avail = upsertParsedWeek(parsed);
        syncStoreMtimeFromNative();
        return JSON.stringify(avail.map(w => w.week_end_date));
      } catch (e) {
        console.error('Failed ingesting week HTML:', e);
        return '[]';
      }
    },
    ingestTimeoffHtml: function (rawHtml) {
      try {
        const parsed = parseTimeoffHtml(rawHtml);
        upsertParsedTimeoff(parsed);
        try { localStorage.setItem('tvc_last_timeoff_sync_ms', String(Date.now())); } catch (e) {}
        syncStoreMtimeFromNative();
        return 'OK';
      } catch (e) {
        console.error('Failed ingesting timeoff HTML:', e);
        return 'ERR';
      }
    },
    shouldSkipTimeoffSync: function () {
      try {
        const lastMs = Number(localStorage.getItem('tvc_last_timeoff_sync_ms') || '0');
        if (!lastMs || (Date.now() - lastMs) >= 12 * 3600 * 1000) return '0';
        const db = loadDatabase();
        return (Array.isArray(db.entitlements) && db.entitlements.length > 0) ? '1' : '0';
      } catch (e) {
        return '0';
      }
    },
    ingestPaychecksHtml: function (rawHtml) {
      try {
        const parsedList = parseDayforceEarningsHtml(rawHtml);
        upsertPaychecks(parsedList);
        syncStoreMtimeFromNative();
        return JSON.stringify(parsedList.map(p => ({
          statement_id: p.statement_id,
          pay_date: p.pay_date,
          check_type: p.check_type
        })));
      } catch (e) {
        console.error('Failed ingesting paychecks HTML:', e);
        return '[]';
      }
    },
    ingestPaycheckDetailHtml: function (rawHtml, stmtId, payDate, checkType, statementImage, snapDiag) {
      try {
        const isNativeFile = statementImage === 'NATIVE_FILE';
        let resolvedImage = (!isNativeFile && typeof statementImage === 'string') ? statementImage : '';
        if (!isNativeFile
          && (!resolvedImage || !resolvedImage.startsWith('data:image/'))
          && typeof window.AndroidNative !== 'undefined'
          && typeof window.AndroidNative.consumePendingSnapshot === 'function') {
          try {
            const nativeImg = window.AndroidNative.consumePendingSnapshot();
            if (typeof nativeImg === 'string' && nativeImg.startsWith('data:image/')) {
              resolvedImage = nativeImg;
            }
          } catch (eSnap) { }
        }
        const parsed = parseDayforceStatementDetailHtml(rawHtml, stmtId || null, payDate || null, checkType || 'Normal');
        const hasInlineImg = typeof resolvedImage === 'string' && resolvedImage.startsWith('data:image/');
        const hasImg = isNativeFile || hasInlineImg;
        if (parsed) {
          if (!parsed.details || typeof parsed.details !== 'object') parsed.details = {};
          if (isNativeFile) {
            parsed.details.has_snapshot = true;
            delete parsed.details.statement_image;
            parsed.details.snapshot_diag = '';
          } else if (hasInlineImg) {
            parsed.details.statement_image = resolvedImage;
            parsed.details.has_snapshot = true;
            parsed.details.snapshot_diag = '';
          } else if (snapDiag) {
            parsed.details.snapshot_diag = String(snapDiag);
          }
          upsertPaychecks([parsed]);
          syncStoreMtimeFromNative();
          return 'OK';
        }
        if (hasImg && stmtId) {
          const detObj = isNativeFile
            ? { has_snapshot: true, snapshot_diag: '' }
            : { statement_image: resolvedImage, has_snapshot: true, snapshot_diag: '' };
          upsertPaychecks([{
            statement_id: String(stmtId),
            pay_date: normalizeDayforceDate(payDate || ''),
            check_type: checkType || 'Normal',
            details: detObj
          }]);
          syncStoreMtimeFromNative();
          return 'OK';
        }
        return 'EMPTY';
      } catch (e) {
        console.error('Failed ingesting paycheck detail HTML:', e);
        return 'ERR';
      }
    },
    reloadFromDiskIfUpdated: function () {
      if (typeof window.AndroidNative === 'undefined' || typeof window.AndroidNative.loadStateJson !== 'function') {
        return false;
      }
      const diskMtime = typeof window.AndroidNative.getStoreLastModified === 'function'
        ? Number(window.AndroidNative.getStoreLastModified()) || 0
        : 0;
      if (diskMtime > 0 && diskMtime <= lastLoadedStoreMtime && cachedDb !== null) {
        return false;
      }
      const raw = window.AndroidNative.loadStateJson();
      if (!raw || !raw.trim()) return false;
      try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {
          cachedDb = parsed;
          if (diskMtime > 0) lastLoadedStoreMtime = diskMtime;
          return true;
        }
      } catch (e) { }
      return false;
    },
    getNewTimecardsJson: function () {
      return JSON.stringify(syncState.new_timecards || []);
    },
    getNewAuditsJson: function () {
      return JSON.stringify(syncState.new_audits || []);
    },
    getOptionDayAlertsJson: function () {
      return JSON.stringify(syncState.option_day_alerts || []);
    },
    ingestLegacyPaycheckDetailsHtml: function (rawHtml) {
      try {
        const parsedList = parseLegacyPaycheckDetailsHtml(rawHtml);
        if (parsedList.length > 0) {
          upsertPaychecks(parsedList);
          syncStoreMtimeFromNative();
        }
        return JSON.stringify({ ok: true, count: parsedList.length });
      } catch (e) {
        console.error('Failed ingesting legacy paychecks HTML:', e);
        return JSON.stringify({ ok: false, count: 0 });
      }
    },
    ingestCorrectionsJson: function (corrsJson) {
      try {
        const list = JSON.parse(corrsJson || '[]');
        if (!Array.isArray(list) || list.length === 0) return 0;
        const db = loadDatabase();
        if (!Array.isArray(db.corrections)) db.corrections = [];
        const vault = loadPermanentArchiveVault();
        if (!Array.isArray(vault.corrections)) vault.corrections = [];

        const mergeInto = (target) => {
          const idxByKey = new Map();
          target.forEach((c, i) => idxByKey.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, i));
          let updated = 0;
          list.forEach(c => {
            if (!c || typeof c !== 'object') return;
            const ed = String(c.edited_by || '').trim();
            const cleanEd = (ed.toLowerCase() === 'more_vert' || ed.toLowerCase() === 'more vert') ? '' : ed;
            const cleanCorr = { ...c, edited_by: cleanEd };
            const k = `${cleanCorr.timestamp}|${cleanCorr.item}|${cleanCorr.old_val}|${cleanCorr.new_val}`;
            if (!idxByKey.has(k)) {
              idxByKey.set(k, -1);
              target.unshift(cleanCorr);
              updated++;
            } else {
              const idx = idxByKey.get(k);
              if (idx >= 0 && target[idx]) {
                const prevEd = String(target[idx].edited_by || '').trim().toLowerCase();
                if (cleanEd && (!prevEd || prevEd === 'more_vert' || prevEd === 'more vert')) {
                  target[idx].edited_by = cleanEd;
                  updated++;
                }
              }
            }
          });
          return updated;
        };

        const count = mergeInto(db.corrections);
        mergeInto(vault.corrections);
        saveDatabase(db);
        savePermanentArchiveVault(vault);
        return count;
      } catch (e) {
        return 0;
      }
    },
    getDatesNeedingCorrectionsJson: function (weekEndDate) {
      try {
        const db = loadDatabase();
        const vault = loadPermanentArchiveVault();
        const targetWeek = String(weekEndDate || (db.weeks && db.weeks[0] && db.weeks[0].week_end_date) || '').trim();
        if (!targetWeek) return '[]';
        const allAudits = (vault.audit_logs && vault.audit_logs.length > 0) ? vault.audit_logs : (db.audit_logs || []);
        const weekAudits = allAudits.filter(a => a && String(a.week_end_date || '') === targetWeek);
        if (weekAudits.length === 0) return '[]';

        const allCorrs = [].concat(db.corrections || [], vault.corrections || []);
        const monthMap = { jan: '01', feb: '02', mar: '03', apr: '04', may: '05', jun: '06', jul: '07', aug: '08', sep: '09', oct: '10', nov: '11', dec: '12' };
        const namedDates = new Set();
        allCorrs.forEach(c => {
          if (!c || !c.edited_by) return;
          const ed = String(c.edited_by).trim().toLowerCase();
          if (!ed || ed === 'more_vert' || ed === 'more vert' || ed === 'unknown') return;
          const ts = String(c.timestamp || '');
          const mIso = ts.match(/(\d{4})-(\d{2})-(\d{2})/);
          if (mIso) namedDates.add(mIso[0]);
          const mDmy = ts.match(/(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})/);
          if (mDmy && monthMap[mDmy[2].toLowerCase()]) {
            namedDates.add(`${mDmy[3]}-${monthMap[mDmy[2].toLowerCase()]}-${String(parseInt(mDmy[1], 10)).padStart(2, '0')}`);
          }
          const mUs = ts.match(/(\d{1,2})\/(\d{1,2})\/(\d{4})/);
          if (mUs) namedDates.add(`${mUs[3]}-${String(parseInt(mUs[1], 10)).padStart(2, '0')}-${String(parseInt(mUs[2], 10)).padStart(2, '0')}`);
        });

        const addDaysIso = (iso, delta) => {
          const d = new Date(`${iso}T00:00:00Z`);
          if (isNaN(d.getTime())) return '';
          d.setUTCDate(d.getUTCDate() + delta);
          return d.toISOString().slice(0, 10);
        };

        const out = [];
        const seen = new Set();
        weekAudits.forEach(a => {
          const ad = String(a.date || a.shift_date || '').trim();
          if (!ad) return;
          const nextD = addDaysIso(ad, 1);
          if (namedDates.has(ad) || (nextD && namedDates.has(nextD))) return;
          if (!seen.has(ad)) { seen.add(ad); out.push(ad); }
          if (nextD && !seen.has(nextD)) { seen.add(nextD); out.push(nextD); }
        });
        return JSON.stringify(out);
      } catch (e) {
        return '[]';
      }
    },
    filterMissingLegacyPaycheckDtosJson: function (dtosJson) {
      try {
        const incoming = JSON.parse(dtosJson || '[]');
        const db = loadDatabase();
        const vault = loadPermanentArchiveVault();
        const merged = mergePaycheckLists(vault.paychecks || [], db.paychecks || []);
        const doneIds = new Set(
          merged.filter(p => p && Number(p.gross_pay) > 0.005).map(p => String(p.statement_id))
        );
        const missing = incoming.filter(item => item && item.CheckNumber && !doneIds.has(String(item.CheckNumber)));
        return JSON.stringify(missing);
      } catch (e) {
        return dtosJson || '[]';
      }
    },
    getSyncedFinalWeekDatesJson: function () {
      try {
        const db = loadDatabase();
        const vault = loadPermanentArchiveVault();
        const finalDates = [];
        const allWeeks = (db.weeks || []).slice().sort((a, b) => String(b.week_end_date || '').localeCompare(String(a.week_end_date || '')));
        let checkedNewestFinal = false;
        let lastFinalCheckMs = 0;
        try { lastFinalCheckMs = Number(localStorage.getItem('tvc_newest_final_checked_ms') || '0'); } catch (e) {}
        const newestFinalWithinCooldown = lastFinalCheckMs > 0 && (Date.now() - lastFinalCheckMs) < 12 * 3600 * 1000;

        allWeeks.forEach(w => {
          if (!w || !w.week_end_date || w.status === 'Pending') return;
          const det = (db.week_details && db.week_details[w.week_end_date]) || (vault.week_details && vault.week_details[w.week_end_date]);
          const hasShifts = !!(det && Array.isArray(det.shifts) && det.shifts.length > 0);
          if (!hasShifts) return;
          // Throttle re-checking the single newest Final week to once every 12h so repeat syncs only touch 1 week
          if (!checkedNewestFinal) {
            checkedNewestFinal = true;
            if (!newestFinalWithinCooldown) {
              try { localStorage.setItem('tvc_newest_final_checked_ms', String(Date.now())); } catch (e) {}
              return;
            }
          }
          finalDates.push(w.week_end_date);
        });
        return JSON.stringify(finalDates);
      } catch (e) {
        return '[]';
      }
    },
    filterMissingPaycheckDetailIdsJson: function (statementsJson, maxDetails) {
      try {
        const incoming = JSON.parse(statementsJson || '[]');
        const db = loadDatabase();
        const vault = loadPermanentArchiveVault();
        const merged = mergePaycheckLists(vault.paychecks || [], db.paychecks || []);
        const completeIds = new Set(
          merged
            .filter(p => p && paycheckHasSnapshot(p))
            .map(p => String(p.statement_id))
        );
        // Combine newly scraped rows with ALL vaulted 2026+ Dayforce checks so virtualized off-screen checks are never left behind
        const candidateMap = new Map();
        (incoming || []).forEach(item => {
          if (item && item.statement_id && !completeIds.has(String(item.statement_id))) {
            candidateMap.set(String(item.statement_id), {
              statement_id: String(item.statement_id),
              pay_date: item.pay_date || '',
              check_type: item.check_type || 'Normal'
            });
          }
        });
        if ((Number(maxDetails) || 0) > 4) {
          merged.forEach(p => {
            if (!p || !p.statement_id || !p.pay_date) return;
            if (p.details && (p.details.source === 'legacy_vpaychk' || p.details.statement_text)) return;
            if (String(p.pay_date).slice(0, 4) < '2026') return;
            const sid = String(p.statement_id);
            if (!completeIds.has(sid) && !candidateMap.has(sid)) {
              candidateMap.set(sid, {
                statement_id: sid,
                pay_date: p.pay_date,
                check_type: p.check_type || 'Normal'
              });
            }
          });
        }
        const sortedCandidates = Array.from(candidateMap.values()).sort((a, b) =>
          (String(b.pay_date || '') + '|' + b.statement_id).localeCompare(String(a.pay_date || '') + '|' + a.statement_id)
        );
        const limit = Number(maxDetails) || 30;
        return JSON.stringify(sortedCandidates.slice(0, limit));
      } catch (e) {
        return statementsJson || '[]';
      }
    },
    getDayforcePaycheckStatsJson: function () {
      try {
        const db = loadDatabase();
        const vault = loadPermanentArchiveVault();
        const merged = mergePaycheckLists(vault.paychecks || [], db.paychecks || []);
        let total = 0;
        let withSnapshot = 0;
        let newestMs = 0;
        merged.forEach(p => {
          if (!p) return;
          if (p.details && (p.details.source === 'legacy_vpaychk' || p.details.statement_text)) return;
          if (!isPlausiblePayDate(p.pay_date)) {
            // Force a 12-month #dgrid_0 sweep to repair any check whose pay_date was poisoned by Dayforce's 12/31/1969 Summary tab
            total++;
            return;
          }
          if (String(p.pay_date).slice(0, 4) < '2026') return;
          total++;
          if (paycheckHasSnapshot(p)) withSnapshot++;
          const ms = parseIsoDateMs(p.pay_date);
          if (ms !== null && ms > newestMs) newestMs = ms;
        });
        const latestAgeDays = newestMs ? Math.max(0, Math.floor((Date.now() - newestMs) / 86400000)) : 9999;
        return JSON.stringify({ total, withSnapshot, latestAgeDays });
      } catch (e) {
        return JSON.stringify({ total: 0, withSnapshot: 0, latestAgeDays: 9999 });
      }
    },
    getStoreSnapshot: function () {
      return loadDatabase();
    },
    recordBackgroundSyncComplete: function (message, statusLabel) {
      const db = loadDatabase();
      const nowStamp = new Date().toISOString().replace('T', ' ').slice(0, 19);
      db.latest_log = {
        status: statusLabel || 'Background Sync',
        message: message || 'Checked for new timecards in background.',
        timestamp: nowStamp
      };
      saveDatabase(db);
      syncState.latest_log = db.latest_log;
      syncStoreMtimeFromNative();
      return 'OK';
    },
    updateProgress: function (percent, stage, message, requiresLogin) {
      syncState.sync_in_progress = true;
      syncState.percent = percent;
      syncState.stage = stage;
      syncState.message = message;
      syncState.requires_login = !!requiresLogin;
    },
    finishSync: function (success, message, weeksSynced, requiresLogin) {
      syncState.sync_in_progress = false;
      syncState.percent = success ? 100 : 0;
      syncState.stage = success ? 'Sync Complete!' : (requiresLogin ? 'Login Required' : 'Sync Ended');
      syncState.message = message;
      syncState.requires_login = !!requiresLogin;
      syncState.latest_log = {
        status: success ? 'SUCCESS' : 'FAILED',
        message: message,
        weeks_synced: weeksSynced || 0
      };
      const db = loadDatabase();
      db.latest_log = syncState.latest_log;
      saveDatabase(db);
    },
    onOtaUpdateReady: function (details) {
      if (typeof window.showOtaUpdateReadyBanner === 'function') {
        window.showOtaUpdateReadyBanner(details);
      }
    },
    onOtaCheckResult: function (result) {
      if (typeof window.showOtaCheckResult === 'function') {
        window.showOtaCheckResult(result);
      }
    },
    onApkUpdateAvailable: function (details) {
      if (typeof window.showApkUpdateBanner === 'function') {
        window.showApkUpdateBanner(details);
      }
    },
    onApkDownloadStatus: function (status) {
      if (typeof window.showApkDownloadStatus === 'function') {
        window.showApkDownloadStatus(status);
      }
    }
  };

  // Intercept /api/* calls when running as a standalone Android app
  const originalFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url ? input.url : '');
    if (!isStandaloneAndroid() || !url.includes('/api/')) {
      return originalFetch(input, init);
    }

    const db = loadDatabase();
    const makeJsonResponse = (obj, status = 200) => {
      return new Response(JSON.stringify(obj), {
        status: status,
        headers: { 'Content-Type': 'application/json' }
      });
    };

    if (url.endsWith('/api/ota/status')) {
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.getOtaStatusJson) {
        try {
          const info = JSON.parse(window.AndroidNative.getOtaStatusJson());
          const repo = info.github_repo || 'solotreason/TvC';
          const canSelfInstall = typeof window.AndroidNative.downloadAndInstallApk === 'function';
          const nativeApkBuild = typeof window.AndroidNative.getApkBuild === 'function'
            ? Number(window.AndroidNative.getApkBuild()) || 0
            : Number(info.apk_build) || 0;
          info.can_self_install_apk = canSelfInstall;
          info.apk_url = info.apk_url || `https://github.com/${repo}/releases/latest/download/Timecard-Tracker.apk`;
          if (nativeApkBuild > 0) {
            info.apk_build = nativeApkBuild;
            const targetApkBuild = Number(info.remote_apk_build || 0);
            info.apk_update_available = Boolean(targetApkBuild > nativeApkBuild);
          } else {
            info.apk_build = info.build || 'Installed';
            info.apk_update_available = Boolean(info.apk_update_available);
          }
          return makeJsonResponse(info);
        } catch (e) { }
      }
      return makeJsonResponse({ version: '2.4.7', build: 2026111406, apk_build: 2026111406, github_repo: 'solotreason/TvC' });
    }

    if (url.endsWith('/api/ota/install-apk')) {
      let body = {};
      try {
        if (init && init.body) body = JSON.parse(init.body);
      } catch (e) { }
      const apkUrl = body.apk_url || 'https://github.com/solotreason/TvC/releases/latest/download/Timecard-Tracker.apk';
      if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.downloadAndInstallApk === 'function') {
        window.AndroidNative.downloadAndInstallApk(apkUrl);
        return makeJsonResponse({ started: true, self_install: true });
      }
      return makeJsonResponse({ started: false, self_install: false, apk_url: apkUrl });
    }

    if (url.endsWith('/api/ota/check')) {
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.checkForUpdates) {
        window.AndroidNative.checkForUpdates(true);
        return makeJsonResponse({ message: 'Update check initiated' });
      }
      return makeJsonResponse({ message: 'Running on web' });
    }

    if (url.endsWith('/api/ota/reload')) {
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.reloadApp) {
        window.AndroidNative.reloadApp();
      } else {
        window.location.reload();
      }
      return makeJsonResponse({ message: 'Reloading...' });
    }

    if (url.endsWith('/api/ota/rollback')) {
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.resetOtaToFactory) {
        window.AndroidNative.resetOtaToFactory();
      }
      return makeJsonResponse({ message: 'Rollback initiated' });
    }

    const getArchivedWeeksFromList = (list) => {
      const newestMonth = list.length > 0 ? (list[0].week_end_date || '').slice(0, 7) : '';
      const currentArchived = list.filter((w, idx) =>
        idx >= 8 ||
        (w.week_end_date || '').slice(0, 7) < newestMonth ||
        (w.status !== 'Pending' && list.length > 1)
      );

      // Cumulatively merge with permanent archive vault so past months are never lost
      const vault = loadPermanentArchiveVault();
      const map = new Map();
      (vault.archived_weeks || []).forEach(w => map.set(w.week_end_date, w));
      currentArchived.forEach(w => map.set(w.week_end_date, w));
      return Array.from(map.values()).sort((a, b) => b.week_end_date.localeCompare(a.week_end_date));
    };

    if (url.endsWith('/api/weeks') || url.includes('/api/weeks?')) {
      const isFast = url.includes('fast=1');
      const sortedWeeks = (db.weeks || []).filter(w => w && extractValidIsoDate(w.week_end_date));
      const archived = isFast
        ? []
        : getArchivedWeeksFromList(sortedWeeks).filter(w => w && extractValidIsoDate(w.week_end_date));
      return makeJsonResponse({
        weeks: sortedWeeks.slice(0, 8),
        archived_weeks: archived
      });
    }

    if (url.endsWith('/api/archive/sync')) {
      let body = { archived_weeks: [], week_details: {} };
      try {
        if (init && init.body) body = Object.assign(body, JSON.parse(init.body));
      } catch (e) { }

      const vault = loadPermanentArchiveVault();
      const map = new Map();
      (vault.archived_weeks || []).forEach(w => map.set(w.week_end_date, w));
      (body.archived_weeks || []).forEach(w => {
        if (w && w.week_end_date) map.set(w.week_end_date, w);
      });

      const mergedWeeks = Array.from(map.values()).sort((a, b) => b.week_end_date.localeCompare(a.week_end_date));
      const mergedDetails = Object.assign({}, vault.week_details || {}, body.week_details || {});

      // Merge audit logs
      const auditMap = new Map();
      (vault.audit_logs || []).forEach(a => auditMap.set(`${a.week_end_date}|${a.date}|${a.field_name}|${a.old_value}|${a.new_value}`, a));
      (body.audit_logs || []).forEach(a => auditMap.set(`${a.week_end_date}|${a.date}|${a.field_name}|${a.old_value}|${a.new_value}`, a));

      // Merge corrections
      const corrMap = new Map();
      (vault.corrections || []).forEach(c => corrMap.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, c));
      (body.corrections || []).forEach(c => corrMap.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, c));

      const updatedVault = {
        emp_id: body.emp_id || vault.emp_id || '',
        archived_weeks: mergedWeeks,
        week_details: mergedDetails,
        audit_logs: Array.from(auditMap.values()),
        corrections: Array.from(corrMap.values()),
        paychecks: mergePaycheckLists(vault.paychecks || [], body.paychecks || [])
      };

      persistPermanentArchiveVault(updatedVault);

      return makeJsonResponse({
        success: true,
        total_archived_weeks: mergedWeeks.length,
        archived_weeks: mergedWeeks
      });
    }

    if (url.endsWith('/api/archive')) {
      const sortedWeeks = db.weeks || [];
      return makeJsonResponse({
        archived_weeks: getArchivedWeeksFromList(sortedWeeks),
        active_week_limit: 8
      });
    }

    const weekMatch = url.match(/\/api\/weeks\/([^/?#]+)/);
    if (weekMatch) {
      const weekDate = decodeURIComponent(weekMatch[1]);
      let detail = db.week_details && db.week_details[weekDate];
      if (!detail) {
        // Fallback to permanent archive vault
        const vault = loadPermanentArchiveVault();
        detail = vault.week_details && vault.week_details[weekDate];
      }
      if (!detail) {
        return makeJsonResponse({ detail: 'Week not found' }, 404);
      }

      let stHrs = 0, otHrs = 0, dtHrs = 0, stAmt = 0, otAmt = 0, dtAmt = 0, lateCount = 0;
      (detail.shifts || []).forEach(s => {
        if (s.is_late) lateCount += 1;
        (s.details || []).forEach(det => {
          stHrs += det.st_hrs || 0;
          otHrs += det.ot_hrs || 0;
          dtHrs += det.dt_hrs || 0;
          stAmt += det.st_amt || 0;
          otAmt += det.ot_amt || 0;
          dtAmt += det.dt_amt || 0;
        });
      });

      detail.totals = {
        st_hrs: Number(stHrs.toFixed(2)),
        ot_hrs: Number(otHrs.toFixed(2)),
        dt_hrs: Number(dtHrs.toFixed(2)),
        st_amt: Number(stAmt.toFixed(2)),
        ot_amt: Number(otAmt.toFixed(2)),
        dt_amt: Number(dtAmt.toFixed(2)),
        late_count: lateCount
      };
      return makeJsonResponse(detail);
    }

    if (url.endsWith('/api/timeoff')) {
      return makeJsonResponse(db.timeoff || { profile: null, entitlements: [] });
    }

    if (url.endsWith('/api/audit-history')) {
      const vault = loadPermanentArchiveVault();
      const auditMap = new Map();
      (db.audit_logs || []).forEach(a => auditMap.set(`${a.week_end_date}|${a.date}|${a.field_name}|${a.old_value}|${a.new_value}`, a));
      (vault.audit_logs || []).forEach(a => {
        const k = `${a.week_end_date}|${a.date}|${a.field_name}|${a.old_value}|${a.new_value}`;
        if (!auditMap.has(k)) auditMap.set(k, a);
      });
      const combinedAudits = Array.from(auditMap.values()).sort((a, b) => String(b.detected_at || b.date || '').localeCompare(String(a.detected_at || a.date || '')));
      return makeJsonResponse({ audit_logs: combinedAudits });
    }

    if (url.endsWith('/api/corrections')) {
      const vault = loadPermanentArchiveVault();
      const corrMap = new Map();
      (db.corrections || []).forEach(c => corrMap.set(`${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`, c));
      (vault.corrections || []).forEach(c => {
        const k = `${c.timestamp}|${c.item}|${c.old_val}|${c.new_val}`;
        if (!corrMap.has(k)) corrMap.set(k, c);
      });
      const combinedCorrs = Array.from(corrMap.values()).sort((a, b) => String(b.timestamp || '').localeCompare(String(a.timestamp || '')));
      return makeJsonResponse({ corrections: combinedCorrs });
    }

    const snapMatch = url.match(/\/api\/paychecks\/([^/?#]+)\/snapshot$/);
    if (snapMatch) {
      const stmtId = decodeURIComponent(snapMatch[1]);
      let img = '';
      if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.loadPaycheckSnapshot === 'function') {
        try {
          img = window.AndroidNative.loadPaycheckSnapshot(stmtId) || '';
        } catch (e) { }
      }
      if (!img) {
        const vault = loadPermanentArchiveVault();
        const merged = mergePaycheckLists(vault.paychecks || [], db.paychecks || []);
        const found = merged.find(p => p && String(p.statement_id) === String(stmtId));
        if (found && found.details && typeof found.details.statement_image === 'string') {
          img = found.details.statement_image;
        }
      }
      return makeJsonResponse({ statement_id: stmtId, statement_image: img });
    }

    if (url.endsWith('/api/paychecks')) {
      const vault = loadPermanentArchiveVault();
      const mergedPaychecks = mergePaycheckLists(vault.paychecks || [], db.paychecks || []);
      // Reconcile has_snapshot flag for 2026+ Dayforce checks (~50 items max, <2ms) so on-disk snap_<id>.enc files always display
      mergedPaychecks.forEach(p => {
        if (p && p.pay_date && String(p.pay_date).slice(0, 4) >= '2026') {
          if (!p.details || typeof p.details !== 'object') p.details = {};
          if (p.details.has_snapshot !== true && paycheckHasSnapshot(p)) {
            p.details.has_snapshot = true;
          }
        }
      });
      const validPaychecks = mergedPaychecks.filter(p => p && isPlausiblePayDate(p.pay_date));
      const allWeeksMap = new Map();
      (vault.archived_weeks || []).concat(db.weeks || []).forEach(w => {
        if (w && w.week_end_date) allWeeksMap.set(w.week_end_date, w);
      });
      const reconciled = reconcilePaychecksWithWeeks(validPaychecks, Array.from(allWeeksMap.values()));
      const totalNet = Number(reconciled.reduce((acc, p) => acc + (Number(p.net_pay) || 0), 0).toFixed(2));
      const totalGross = Number(reconciled.reduce((acc, p) => acc + ((Number(p.gross_pay) || 0) > 0 ? Number(p.gross_pay) : 0), 0).toFixed(2));
      const years = Array.from(new Set(reconciled.map(p => String(p.pay_date || '').slice(0, 4)).filter(y => y.length === 4))).sort((a, b) => b.localeCompare(a));
      return makeJsonResponse({
        paychecks: reconciled,
        summary: {
          total_count: reconciled.length,
          total_net: totalNet,
          total_gross: totalGross,
          latest_paycheck: reconciled.length > 0 ? reconciled[0] : null,
          years: years
        }
      });
    }

    if (url.endsWith('/api/auth/status')) {
      let loggedIn = false;
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.isLoggedIn) {
        loggedIn = !!window.AndroidNative.isLoggedIn();
      }
      return makeJsonResponse({
        logged_in: loggedIn,
        message: loggedIn ? 'Logged In' : 'Not logged in'
      });
    }

    if (url.endsWith('/api/auth/login')) {
      syncState.sync_in_progress = true;
      syncState.percent = 15;
      syncState.new_timecards = [];
      syncState.new_audits = [];
      syncState.option_day_alerts = [];
      syncState.stage = 'Awaiting Portal Login';
      syncState.message = 'Complete your login & 2FA in the login sheet...';
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.openLoginSheet) {
        window.AndroidNative.openLoginSheet();
      }
      return makeJsonResponse({ message: 'Login sheet opened' });
    }

    if (url.endsWith('/api/auth/logout')) {
      saveDatabase(getEmptyDatabase());
      if (typeof window.AndroidNative !== 'undefined' && window.AndroidNative.logoutSession) {
        window.AndroidNative.logoutSession();
      }
      syncState.sync_in_progress = false;
      syncState.percent = 0;
      syncState.new_timecards = [];
      syncState.new_audits = [];
      syncState.option_day_alerts = [];
      syncState.stage = 'Logged Out';
      syncState.message = 'Logged out of portal session.';
      syncState.requires_login = false;
      return makeJsonResponse({ success: true, logged_in: false, message: 'Successfully logged out.' });
    }

    if (url.endsWith('/api/sync')) {
      let body = { max_weeks: 0, headless: true, sync_timeoff: true };
      try {
        if (init && init.body) body = Object.assign(body, JSON.parse(init.body));
      } catch (e) { }

      const maxWeeks = Number(body.max_weeks) || 0;
      const syncTimeoff = body.sync_timeoff !== false;

      syncState.sync_in_progress = true;
      syncState.percent = 5;
      syncState.new_timecards = [];
      syncState.new_audits = [];
      syncState.option_day_alerts = [];
      syncState.stage = maxWeeks === 1 ? 'Refreshing Current Week' : 'Starting';
      syncState.message = maxWeeks === 1
        ? 'Refreshing current pending week only...'
        : 'Initializing on-device background sync (all 8+ weeks)...';
      syncState.requires_login = false;

      if (typeof window.AndroidNative !== 'undefined') {
        if (body.headless === false && window.AndroidNative.openLoginSheet) {
          window.AndroidNative.openLoginSheet();
        } else if (window.AndroidNative.startBackgroundSyncWithOptions) {
          window.AndroidNative.startBackgroundSyncWithOptions(maxWeeks, syncTimeoff);
        } else if (window.AndroidNative.startBackgroundSync) {
          window.AndroidNative.startBackgroundSync();
        }
      }
      return makeJsonResponse({
        message: 'Android background sync started',
        max_weeks: maxWeeks,
        sync_timeoff: syncTimeoff
      });
    }

    if (url.endsWith('/api/cloud-sync/status')) {
      try {
        if (typeof window.AndroidNative !== 'undefined' && typeof window.AndroidNative.getCloudSyncConfigJson === 'function') {
          return makeJsonResponse(JSON.parse(window.AndroidNative.getCloudSyncConfigJson() || '{}'));
        }
      } catch (e) {}
      return makeJsonResponse({ configured: false, url: '', has_token: false, has_passphrase: false });
    }

    if (url.endsWith('/api/status')) {
      return makeJsonResponse({
        sync_in_progress: syncState.sync_in_progress,
        percent: syncState.percent,
        stage: syncState.stage,
        message: syncState.message,
        requires_login: syncState.requires_login,
        new_timecards: syncState.new_timecards || [],
        new_audits: syncState.new_audits || [],
        option_day_alerts: syncState.option_day_alerts || [],
        latest_log: syncState.latest_log || db.latest_log
      });
    }

    return originalFetch(input, init);
  };
})();

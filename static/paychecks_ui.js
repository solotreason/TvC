/**
 * Paycheck Statement Modal & Pinch/Tap Zoom UI for TvC - Timecard Viewer.
 * Extracted from app.js to keep frontend modules focused and maintainable.
 */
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
            class="w-full max-w-none h-auto block rounded cursor-zoom-in select-none" draggable="false" />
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
      stmtImgEl.style.setProperty('--zoom-width', `${Math.round(clamped * 100)}%`);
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
      if (window.TvcModal) window.TvcModal.close(modal);
      else modal.classList.add('hidden');
      openArchivedWeekInViewer(linkedWeek.week_end_date, linkedWeek.status || 'Archived');
    });
  }

  if (window.TvcModal) window.TvcModal.open(modal);
  else modal.classList.remove('hidden');
}

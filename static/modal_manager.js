/**
 * Unified Modal & UI Helpers for TvC - Timecard Viewer.
 * Provides consistent Escape key handling, backdrop click-to-close, focus restoration,
 * and CSS-custom-property progress bar updates (avoiding inline style width attributes).
 */
(function () {
  const lastFocusByModal = new WeakMap();

  function openModal(modalEl) {
    if (!modalEl) return;
    if (document.activeElement && document.activeElement instanceof HTMLElement) {
      lastFocusByModal.set(modalEl, document.activeElement);
    }
    modalEl.classList.remove('hidden');
  }

  function closeModal(modalEl) {
    if (!modalEl) return;
    modalEl.classList.add('hidden');
    const prev = lastFocusByModal.get(modalEl);
    if (prev && typeof prev.focus === 'function' && document.contains(prev)) {
      try { prev.focus(); } catch (e) {}
    }
  }

  function bindModal(modalEl, closeBtnEl, onClose) {
    if (!modalEl) return;
    const doClose = () => {
      closeModal(modalEl);
      if (typeof onClose === 'function') onClose();
    };
    if (closeBtnEl) closeBtnEl.addEventListener('click', doClose);
    modalEl.addEventListener('click', (e) => {
      if (e.target === modalEl) doClose();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !modalEl.classList.contains('hidden')) {
        doClose();
      }
    });
  }

  function setProgress(barEl, percent) {
    if (!barEl) return;
    const clamped = Math.max(0, Math.min(100, Number(percent) || 0));
    barEl.style.setProperty('--progress', `${clamped}%`);
  }

  window.TvcModal = { open: openModal, close: closeModal, bind: bindModal };
  window.TvcUi = { setProgress };
})();

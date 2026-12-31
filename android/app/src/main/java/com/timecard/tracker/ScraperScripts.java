package com.timecard.tracker;

/**
 * Reusable JavaScript DOM scraper snippets for UPSers Time Card Viewer & Time Off Viewer.
 * Extracted from MainActivity to reduce inline string bloat and centralize portal DOM selectors.
 */
final class ScraperScripts {

    private ScraperScripts() {}

    static final String BATCH_EXPAND_JS = "(function(){" +
            "try {" +
            "  var lv = document.querySelector('.list-view');" +
            "  if (lv && !lv.classList.contains('active')) lv.click();" +
            "  document.querySelectorAll('tr.timecard-card').forEach(function(r){" +
            "    if(!r.classList.contains('activeRow')) r.click();" +
            "  });" +
            "} catch(e) {}" +
            "return 'EXPANDED';" +
            "})();";

    static final String EXTRACT_TIMECARD_WRAPPER_JS =
            "(function(){var el = document.querySelector('.timecard-wrapper'); " +
            "return el ? el.outerHTML : (document.documentElement ? document.documentElement.outerHTML : '');})()";

    static final String TIMEOFF_READY_JS =
            "(function(){var w = document.querySelector('.timeoff-wrapper'); " +
            "var l = document.querySelector('#tovLoader, #toLoader'); " +
            "var lv = !!(l && window.getComputedStyle(l).display !== 'none'); " +
            "return (w && !lv) ? w.outerHTML : '';})()";
}

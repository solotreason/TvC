"""
Centralized CSS selectors & DOM anchors for UPSers, Microsoft SSO, Dayforce, and Legacy Paycheck portals.
Updating a renamed portal class or ID here propagates across scraper.py and paycheck_scraper.py.
"""

# UPSers Time Card Viewer
TIMECARD_WRAPPER = ".timecard-wrapper"
TIMECARD_LOADER = "#tcvLoader"
TIMECARD_CARD_ROW = "tr.timecard-card"
TIMECARD_DETAIL_ROW = ".shift-detail-table, tr.timecard-detail, tr.activeRow"
TIMECARD_LIST_VIEW_BTN = ".list-view"
TIMECARD_LIST_VIEW_CARDS = ".timecard-list-view tr.timecard-card"
TIMECARD_WEEK_SELECT = ".timecard-date-dropdown select"

# UPSers Corrections Viewer
CORRECTIONS_LOADER = "#viewcorrectionLoader"
CORRECTIONS_ROWS = ".viewcorrections-data__data tr"
CORRECTIONS_ERROR = ".viewcorrections-wrapper__errorMessage"
CORRECTIONS_CLOSE_BTN = ".viewcorrections-popover .cmp-modal__close"
CORRECTIONS_TOGGLE_EDITOR_BTN = ".toggle-editor-btn"
CORRECTIONS_EDITOR_NAME = ".editor-name"

# UPSers Time Off Viewer
TIMEOFF_WRAPPER = ".timeoff-wrapper"
TIMEOFF_LOADER = "#toLoader, .loading-spinner"

# Microsoft SSO & Security Prompts
MS_KMSI_YES_BTN = "#idSIButton9"
MS_KMSI_DESC = "#KmsiDescription"
MS_KMSI_BACK_BTN = "#idBtn_Back"
MS_CRED_INPUTS = (
    "#i0116",
    "#i0118",
    "input[name='loginfmt']",
    "input[type='password']",
    "input[name='otc']",
)
MS_SKIP_SECURITY_SELECTOR = (
    "#btnAskLater, #skipLink, a:has-text('Skip for now'), button:has-text('Skip for now'), "
    "a:has-text('Ask later'), button:has-text('Ask later'), a:has-text('Skip setup'), "
    "button:has-text('Skip setup'), a:has-text('No thanks'), button:has-text('No thanks')"
)

# Dayforce Earnings & Statement Details
DAYFORCE_GRID_ROOT = "#dgrid_0"
DAYFORCE_GRID_ROW = "#dgrid_0 .dgrid-row"
DAYFORCE_SUMMARY_BREAKDOWN = "table.breakdown"

# Legacy 2020-2025 Paycheck Archive
LEGACY_CHECK_ROW = "#tableBodyData tr.checkPayNumberRow"

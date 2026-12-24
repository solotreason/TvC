# TvC - Timecard Viewer 🕒📋🌴
**Version 2.22.2 (Build 2026122301)**

A fast, private, personal web dashboard and standalone Android application for tracking and auditing timecards, punch modifications, audit histories, and leave entitlements. Built with Python, FastAPI, SQLite, MongoDB Atlas cloud vault, Tailwind CSS, and Playwright for automated background sync.

---

## Key Features

### 1. DOT Weekly Remaining Hours Calculator 🚛
- **Federal DOT Compliance**: Automatically tracks remaining on-duty hours (`60.00h` standard DOT limit) to prevent out-of-service violations.
- **Live Visual Status**: Dynamic color badges indicating safety status (`Safe`, `Caution`, `Warning`, or `DOT Limit Reached`).

### 2. Punch Modification Auditor 🔍
- **Targeted Monitoring**: Detects whenever a supervisor or automated system modifies:
  - **Start Time**
  - **End Time**
  - **Meal / Unpaid Deduction**
  - **Pay Code** (on already-worked active shifts)
- **Minute-by-Minute Diffing & Supervisor Attribution**: Records the exact minute diff (e.g., `+4m later`, `-15m earlier`, `+15m meal added`) alongside who modified the punch and the portal reason code.
- **Shift Highlighting**: Flags modified shifts with alert badges directly inside the Time Card table and the dedicated **Punch Change Audits** tab.

### 3. Clean Light Theme & Decimal Punch Format 🎨
- Clean slate and amber typography and table borders (`#1e293b` primary, `#f59e0b` accent, `#dee2e6`).
- Distraction-free interface with accurate decimal punch format (`9.28`) alongside standard clock time (`9:17 AM`).

### 4. `activeRow` Multi-Segment Shift Breakdowns 📑
- Clicking any day expands the inner segment breakdown (e.g. `ROUTE DRIVER` vs `SHUTTLE DRIVER`, `$46.98/hr` base rate, Straight Time vs Overtime hours/earnings).

### 5. Time Off Viewer (`Entitlement Bank`) 🏖️
- Displays leave entitlements parsed directly from the Time Off Viewer:
  - **Vacation (VAC)**: Available hours and next earn date
  - **Sick Leave (SIC)**
  - **Option Week (OPW)**
  - **Option Day (OPT)**
  - **Birthday & Anniversary**

### 6. Smart Shift-Aware Closed-App Background Sync & Precision Notifications 🔔
- **Closed-App Background Polling (`TimecardSyncJobService`)**: Runs automatically even when the app is completely closed:
  - **5–8m Prime Post-Shift Polling**: Checks rapidly around your typical shift end window or whenever an active clock-in punch is open.
  - **10–12m Active Daytime Checks**: Keeps checking while today's shift is unposted, then throttles to **3h** once today's timecard or Option Day is posted (and **2h** overnight) with SHA-256 DOM fingerprint short-circuiting and a **60m failure backoff cooldown** after 3 consecutive errors for near-zero battery usage.
- **Precision Notifications** (lock-screen redacted via `VISIBILITY_PRIVATE`): Alerts strictly on:
  1. **Completed Daily Timecards** (ignores clock-in-only punches until clock-out is posted).
  2. **Supervisor Punch Modifications** (`Start Time`, `End Time`, `Meal/Unpaid`, `Pay Code`).
  3. **Option Day Usage** (detected both when an `OPT`/`OPW` pay code posts on a daily timecard row and when your Time Off Viewer Option Day balance decreases).

### 7. Unified Historical Archive & Encrypted Paycheck Vault (2020–2026+) 🗄️
- **Year → Month Archive**: Unifies historical timecard weeks with **2020–2025 legacy earnings statements** (monospace viewer) and **2026+ Dayforce official PDF statement snapshots** (zoomable viewer).
- **Hardware-Backed Encryption at Rest (Android)**: `timecard_store_v4.json`, `timecard_archive_v1.json`, and each per-check PDF snapshot (`snap_<id>.enc`, loaded on-demand) are encrypted with fail-closed **Android Keystore AES-256-GCM** and written atomically with `fsync`.

### 8. High-Performance & Hardened Architecture ⚡
- **Resource Blocking & Fast First-Paint**: Drops non-essential trackers/assets during background scrapes and renders the active week from the lightweight store before deferring 6-year archive loading.
- **Atomic SQLite & Vault I/O**: SQLite WAL mode with `busy_timeout`, single-transaction per-week writes, `PRAGMA optimize`, and `0600` atomic archive writes.
- **Defense-in-Depth Security**: Strict CSP (`script-src 'self' 'unsafe-eval'`), `X-Frame-Options: DENY`, Origin/Referer CSRF validation, WebView focus/touch/origin isolation, and `assembleRelease` (`debuggable=false`) signed APKs with SHA-256 verification.

---

## How to Run

### 1. Launch the Dashboard
```powershell
python run.py
```
Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)** in your browser (binds to localhost by default).

### 2. Log In & Sync
- **Single Auth Toggle**: Click **"Log In"** in the header to authenticate once; once signed in, the button switches to **"Log Out"**.
- **Unified Sync**: Click **"Sync"** in the header to refresh current & past weeks, Time Off balances, Dayforce 2026+ PDF paycheck snapshots, and (one-time) 2020–2025 legacy paychecks.

### 3. Standalone Android App, Zero-Binary Git & SHA-256 GitHub Releases Pipeline 📱
- **100% Standalone On-Phone Operation**: Runs natively without a background server (`com.timecard.tracker`).
- **Zero-Binary Git + Atomic GitHub Releases Architecture**:
  - Binary build outputs (`Timecard-Tracker.apk` and `static/ota_bundle.zip`) are **not** committed to Git (`*.apk` and `static/*.zip` are gitignored), keeping the repository fast and bloat-free forever.
  - Updaters query `https://github.com/<repo>/releases/latest/download/version.json` **first** (with `raw.githubusercontent.com` and `jsDelivr` fallbacks) so the manifest and binary SHA-256 digests are always served atomically together.
  - **Web UI & Parser Updates (`ota_bundle.zip`)**: Download from GitHub Releases (`releases/latest/download/ota_bundle.zip`), verify cryptographic **SHA-256 (`ota_sha256`)** & ZipSlip/size bounds before extraction, and apply silently without triggering APK reinstall prompts.
  - **Native Android Updates (`Timecard-Tracker.apk`)**: Whenever background sync or native Java code is updated (`--build-apk`), the app displays a single **1-Tap "Install APK Update"** prompt, verifies **SHA-256 (`apk_sha256`)** on the downloaded APK (deleting any corrupted/tampered file immediately on mismatch), and launches Android's `PackageInstaller`.
  - **Automated CI Build, Signing & Release Workflow (`.github/workflows/release.yml`)**: Pushing an updated `version.json` to `main` runs `python -m unittest discover tests -v` as a pre-release quality gate, compiles & signs `Timecard-Tracker.apk` with your `ANDROID_KEYSTORE_BASE64` secret (or carries forward the prior release APK in ~1s on web-only OTA updates), packages `ota_bundle.zip`, computes exact SHA-256 digests, and publishes `version.json`, `ota_bundle.zip`, and `Timecard-Tracker.apk` atomically to the `latest` GitHub Release (`v<version>-<build>`).
- **One-Time GitHub Actions Signing Secret Setup (`ANDROID_KEYSTORE_BASE64`)**:
  ```powershell
  python run.py --export-keystore
  ```
  Encodes `~/.android/debug.keystore` as single-line Base64 and copies it to your clipboard. Add it once under **GitHub → Settings → Secrets and variables → Actions → `ANDROID_KEYSTORE_BASE64`** so CI-built APKs match your phone's installed signing key.
- **Prepare Web-Only OTA Update (Preserves Native APK Build)**:
  ```powershell
  python run.py --pack-ota --notes "UI & parser improvements"
  ```
- **Prepare Full OTA + Native APK Release (Verifies Local Gradle Compile)**:
  ```powershell
  python run.py --pack-ota --build-apk --ver 2.5.4 --notes "Native + web update"
  ```
- **Publish Live Release via GitHub Actions**:
  ```powershell
  git add .
  git commit -m "Release update"
  git push origin main
  ```

### 4. Run Automated Tests & Rebuild Static Tailwind CSS
```powershell
python -m unittest discover tests
# Only needed if you add new Tailwind utility classes in static/index.html or static/app.js:
npx --yes tailwindcss@3 --content "./static/index.html,./static/app.js" -o static/tailwind.css --minify
```

### 5. MongoDB Encryption Configuration (`.env`, gitignored)
- **Encrypted URI (`MONGODB_URI_ENC` + `MONGODB_KEY`)**: Fernet-encrypts your MongoDB connection string at rest.
- **Direct Vault Payload & Snapshot Encryption (`MONGODB_ENCRYPTION_KEY`)**: When set to a 32-byte base64 key, `backend/mongo_vault.py` encrypts both `archive_vault` and `paycheck_snapshots` in MongoDB Atlas with **AES-256-GCM** (`TVC_GCM_V1:`), transparently upgrading any legacy plaintext documents on the next sync. Generate a key with:
  ```powershell
  python -c "import os, base64; print('MONGODB_ENCRYPTION_KEY=' + base64.b64encode(os.urandom(32)).decode())"
  ```
- **Android ↔ Desktop Cloud Sync (`TVC_E2E_V1:`)**: Android has no direct MongoDB driver and only syncs end-to-end encrypted (`PBKDF2-HMAC-SHA256` 150k + `AES-256-GCM`) blobs through `vercel_api/`.

"""
Runner script for Timecard Tracker & Time Off Auditor.
Usage:
  python run.py                        -> Starts the web dashboard at http://localhost:8000 (clean state)
  python run.py --sync                 -> Runs the Playwright sync directly from CLI (all weeks)
  python run.py --seed-sample          -> Seeds database with the provided sample HTML fixtures
  python run.py --pack-ota             -> Bumps web-only OTA release (preserves apk_build; CI publishes GitHub Release)
  python run.py --pack-ota --build-apk -> Bumps OTA + native APK build & verifies local Android APK compile
  python run.py --build-apk            -> Syncs web assets & compiles local standalone Android APK (Timecard-Tracker.apk)
  python run.py --export-keystore      -> Base64-encodes ~/.android/debug.keystore for GitHub Secret ANDROID_KEYSTORE_BASE64
  python run.py --purge-cdn            -> Purges fallback jsDelivr CDN cache for version.json
"""
import argparse
import os
import socket
import subprocess
import sys
import uvicorn

from backend.database import (
    clear_all_data,
    init_db,
    save_parsed_week,
    trigger_full_vault_sync,
    upsert_entitlements,
)
from backend.env_loader import configure_logging
from backend.parser import parse_timecard_html
from backend.scraper import logout_portal_session, run_timecard_sync
from backend.timeoff_parser import parse_timeoff_html
from scripts import release_tools as _rt

# Re-export compute_sha256 for CLI callers & unit tests
compute_sha256 = _rt.compute_sha256


def _runner_root() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def sync_android_assets():
    return _rt.sync_android_assets(root_dir=_runner_root())


def export_keystore_base64(keystore_path: str = None, copy_to_clipboard: bool = True) -> str:
    return _rt.export_keystore_base64(
        keystore_path=keystore_path,
        copy_to_clipboard=copy_to_clipboard,
        root_dir=_runner_root(),
    )


def build_android_apk(update_version_metadata: bool = False, version: str = None, notes: str = None) -> str:
    return _rt.build_android_apk(
        update_version_metadata=update_version_metadata,
        version=version,
        notes=notes,
        root_dir=_runner_root(),
        sync_assets_fn=sync_android_assets,
    )


def purge_jsdelivr_cdn(repo: str = None):
    return _rt.purge_jsdelivr_cdn(repo=repo, root_dir=_runner_root())


def pack_ota(version: str = None, notes: str = None, build_apk: bool = False):
    return _rt.pack_ota(
        version=version,
        notes=notes,
        build_apk=build_apk,
        root_dir=_runner_root(),
        sync_assets_fn=sync_android_assets,
    )


def seed_sample():
    init_db()

    timecard_file = os.path.join(_runner_root(), "test_data", "sample_timecard.html")
    if os.path.exists(timecard_file):
        print("Loading sample timecard data...")
        with open(timecard_file, "r", encoding="utf-8") as f:
            parsed = parse_timecard_html(f.read())
        save_parsed_week(parsed)
        print(f"Successfully seeded week {parsed['week_summary']['week_end_date']}: {len(parsed['shifts'])} shifts.")

    timeoff_file = os.path.join(_runner_root(), "test_data", "sample_timeoff.html")
    parsed_to = None
    if os.path.exists(timeoff_file):
        print("Loading sample time off entitlement bank...")
        with open(timeoff_file, "r", encoding="utf-8") as f:
            parsed_to = parse_timeoff_html(f.read())
        upsert_entitlements(parsed_to["entitlements"], profile=parsed_to.get("profile"))
        print(f"Successfully seeded {len(parsed_to['entitlements'])} leave entitlements.")

    try:
        emp_id = (parsed_to.get("profile") or {}).get("emp_id") if parsed_to else None
        print("Syncing data to local permanent vault and MongoDB Atlas...")
        v_res = trigger_full_vault_sync(emp_id=emp_id)
        if v_res.get("cloud_synced"):
            print("SUCCESS: Seeded data permanently backed up to MongoDB Atlas!")
        else:
            print(f"Local vault updated. MongoDB status: {v_res.get('cloud_synced')}")
    except Exception as ex:
        print(f"Notice during vault sync: {ex}")


def free_port(port: int):
    """Automatically stops any previous server instance occupying the target port on Windows."""
    if os.name != "nt":
        return
    try:
        out = subprocess.check_output(["netstat", "-ano", "-p", "TCP"], text=True, stderr=subprocess.DEVNULL)
        current_pid = os.getpid()
        pids = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].endswith(f":{port}"):
                try:
                    pid = int(parts[4])
                    if pid > 0 and pid != current_pid:
                        pids.add(pid)
                except ValueError:
                    pass
        for pid in pids:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    configure_logging()
    parser = argparse.ArgumentParser(description="TvC - Timecard Viewer")
    parser.add_argument("--sync", action="store_true", help="Run Playwright sync now for all available weeks")
    parser.add_argument("--weeks", type=int, default=0, help="Max weeks to sync (0 = all available, default: 0)")
    parser.add_argument("--headless", action="store_true", help="Run browser in headless mode")
    parser.add_argument("--seed-sample", action="store_true", help="Seed database with sample data")
    parser.add_argument("--build-apk", action="store_true", help="Build standalone Android APK locally")
    parser.add_argument("--pack-ota", action="store_true", help="Prepare release metadata & local OTA bundle")
    parser.add_argument("--export-keystore", action="store_true", help="Base64-encode ~/.android/debug.keystore for GitHub Secret")
    parser.add_argument("--purge-cdn", action="store_true", help="Purge fallback jsDelivr CDN cache for version.json")
    parser.add_argument("--ver", type=str, default=None, help="Set version string for OTA package (e.g. 2.5.4)")
    parser.add_argument("--notes", type=str, default=None, help="Set release notes description for OTA package")
    parser.add_argument("--port", type=int, default=8000, help="Web server port (default: 8000)")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host binding (default: 127.0.0.1 localhost-only)")

    args = parser.parse_args()

    if args.export_keystore:
        if not export_keystore_base64():
            sys.exit(1)
        return

    if args.pack_ota:
        pack_ota(version=args.ver, notes=args.notes, build_apk=args.build_apk)
        if args.purge_cdn:
            purge_jsdelivr_cdn()
        return

    if args.build_apk:
        build_android_apk(update_version_metadata=True, version=args.ver, notes=args.notes)
        if args.purge_cdn:
            purge_jsdelivr_cdn()
        return

    if args.purge_cdn:
        purge_jsdelivr_cdn()
        return

    if args.seed_sample:
        seed_sample()
        return

    if args.sync:
        print("Starting Playwright sync for all available weeks & Time Off Viewer...")
        res = run_timecard_sync(max_weeks=args.weeks, headless=args.headless, sync_timeoff=True)
        if res.get("success"):
            print(f"Sync complete! {res.get('weeks_synced')} week(s) & entitlements saved.")
        else:
            print(f"Sync failed: {res.get('error')}")
        return

    init_db()
    clear_all_data()
    logout_portal_session()
    free_port(args.port)

    local_ip = get_local_ip()
    if args.host == "0.0.0.0" and not os.environ.get("TVC_LOCAL_API_TOKEN"):
        import secrets
        os.environ["TVC_LOCAL_API_TOKEN"] = secrets.token_urlsafe(24)
    print("\n=======================================================")
    print("  TvC - Timecard Viewer is running!")
    print(f"  PC / Mac:      http://localhost:{args.port}")
    if args.host == "0.0.0.0" and local_ip != "127.0.0.1":
        print(f"  LAN (Bearer token required): http://{local_ip}:{args.port}")
    print("=======================================================\n")
    uvicorn.run("backend.app:app", host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()

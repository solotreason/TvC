"""
Release, OTA packaging, Android APK build, keystore export, and CDN purge utilities for TvC.
Extracted from run.py to keep the server/CLI entrypoint lean and maintainable.
"""
import base64
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from typing import Callable, Optional


def default_root_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sync_android_assets(root_dir: Optional[str] = None):
    """Copies static/ web assets into android/app/src/main/assets/www/ (excluding .zip archives)."""
    root_dir = root_dir or default_root_dir()
    static_dir = os.path.join(root_dir, "static")
    assets_www = os.path.join(root_dir, "android", "app", "src", "main", "assets", "www")
    os.makedirs(assets_www, exist_ok=True)

    for existing in os.listdir(assets_www):
        if existing.endswith(".zip"):
            try:
                os.remove(os.path.join(assets_www, existing))
            except Exception:
                pass

    for fname in os.listdir(static_dir):
        if fname.endswith(".zip"):
            continue
        src = os.path.join(static_dir, fname)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(assets_www, fname))
    print(f"Synced clean web assets to {assets_www}")


def compute_sha256(file_path: str) -> str:
    """Computes the lowercase hexadecimal SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _sync_native_apk_version_files(root_dir: str, version_str: str, apk_build: int):
    """Synchronizes APP_BASE_BUILD/APP_BASE_VERSION in MainActivity.java and versionCode/versionName in build.gradle."""
    main_java_path = os.path.join(
        root_dir, "android", "app", "src", "main", "java", "com", "timecard", "tracker", "MainActivity.java"
    )
    if os.path.exists(main_java_path):
        with open(main_java_path, "r", encoding="utf-8") as f:
            java_txt = f.read()
        java_txt = re.sub(r"APP_BASE_BUILD\s*=\s*[0-9]+L;", f"APP_BASE_BUILD = {apk_build}L;", java_txt)
        java_txt = re.sub(r'APP_BASE_VERSION\s*=\s*"[^"]+";', f'APP_BASE_VERSION = "{version_str}";', java_txt)
        with open(main_java_path, "w", encoding="utf-8") as f:
            f.write(java_txt)

    gradle_path = os.path.join(root_dir, "android", "app", "build.gradle")
    if os.path.exists(gradle_path):
        with open(gradle_path, "r", encoding="utf-8") as f:
            gradle_txt = f.read()
        gradle_txt = re.sub(r"versionCode\s+[0-9]+", f"versionCode {apk_build}", gradle_txt)
        gradle_txt = re.sub(r'versionName\s+"[^"]+"', f'versionName "{version_str}"', gradle_txt)
        with open(gradle_path, "w", encoding="utf-8") as f:
            f.write(gradle_txt)


def _write_version_json(root_dir: str, static_dir: str, data: dict):
    """Writes version.json to repo root and mirrors it to static/version.json."""
    v_path = os.path.join(root_dir, "version.json")
    with open(v_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    if os.path.isdir(static_dir):
        shutil.copy2(v_path, os.path.join(static_dir, "version.json"))


def export_keystore_base64(
    keystore_path: Optional[str] = None,
    copy_to_clipboard: bool = True,
    root_dir: Optional[str] = None,
) -> str:
    """Base64-encodes ~/.android/debug.keystore (single-line) for GitHub Secret ANDROID_KEYSTORE_BASE64."""
    root_dir = root_dir or default_root_dir()
    v_path = os.path.join(root_dir, "version.json")
    repo = "solotreason/TvC"
    if os.path.exists(v_path):
        try:
            with open(v_path, "r", encoding="utf-8") as f:
                repo = json.load(f).get("github_repo", repo) or repo
        except Exception:
            pass

    if keystore_path:
        ks_path = os.path.abspath(os.path.expanduser(keystore_path))
    else:
        ks_path = os.path.join(os.path.expanduser("~"), ".android", "debug.keystore")
        if not os.path.isfile(ks_path) and os.environ.get("ANDROID_USER_HOME"):
            alt_path = os.path.join(os.environ["ANDROID_USER_HOME"], "debug.keystore")
            if os.path.isfile(alt_path):
                ks_path = alt_path

    keytool_bin = shutil.which("keytool")
    if not os.path.isfile(ks_path):
        print(f"ERROR: Android debug keystore not found at:\n  {ks_path}", file=sys.stderr)
        return ""

    with open(ks_path, "rb") as f:
        ks_bytes = f.read()
    if not ks_bytes:
        print(f"ERROR: Keystore file at {ks_path} is empty.", file=sys.stderr)
        return ""

    if keystore_path is None and keytool_bin:
        try:
            chk = subprocess.run(
                [keytool_bin, "-list", "-keystore", ks_path, "-storepass", "android", "-alias", "androiddebugkey"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if chk.returncode != 0:
                print("Warning: keytool check could not verify alias 'androiddebugkey' with default password 'android'.")
        except Exception:
            pass

    b64_str = base64.b64encode(ks_bytes).decode("ascii")
    ks_sha256 = hashlib.sha256(ks_bytes).hexdigest().lower()

    copied = False
    if copy_to_clipboard:
        clip_cmd = None
        if os.name == "nt" or shutil.which("clip"):
            clip_cmd = ["clip"]
        elif shutil.which("pbcopy"):
            clip_cmd = ["pbcopy"]
        if clip_cmd:
            try:
                subprocess.run(clip_cmd, input=b64_str.encode("ascii"), check=True, timeout=5)
                copied = True
            except Exception:
                copied = False

    print("\n=======================================================")
    print("  Android Signing Keystore Export (ANDROID_KEYSTORE_BASE64)")
    print(f"  Keystore Path:   {ks_path} ({len(ks_bytes)} bytes)")
    print(f"  Keystore SHA256: {ks_sha256}")
    print(f"  Base64 Length:   {len(b64_str)} chars (single-line, no wraps)")
    if copied:
        print("  Clipboard:       COPIED to system clipboard (ready to Ctrl+V!)")
    elif copy_to_clipboard:
        print("  Clipboard:       Unavailable — copy the single-line Base64 below:")
        print(f"\n{b64_str}\n")
    print(f"  Setup URL:       https://github.com/{repo}/settings/secrets/actions")
    print("=======================================================\n")
    return b64_str


def build_android_apk(
    update_version_metadata: bool = False,
    version: Optional[str] = None,
    notes: Optional[str] = None,
    root_dir: Optional[str] = None,
    sync_assets_fn: Optional[Callable[[], None]] = None,
) -> str:
    """Compiles the standalone Android APK, copies it to Timecard-Tracker.apk, and returns its lowercase SHA-256."""
    root_dir = root_dir or default_root_dir()
    static_dir = os.path.join(root_dir, "static")
    v_path = os.path.join(root_dir, "version.json")
    data = {}
    if update_version_metadata and os.path.exists(v_path):
        try:
            with open(v_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        if version:
            data["version"] = version.strip()
        if notes:
            data["release_notes"] = notes.strip()
        repo = data.get("github_repo", "solotreason/TvC")
        data["github_repo"] = repo
        data["ota_bundle_url"] = f"https://github.com/{repo}/releases/latest/download/ota_bundle.zip"
        data["apk_url"] = f"https://github.com/{repo}/releases/latest/download/Timecard-Tracker.apk"
        if "build" in data:
            data["apk_build"] = int(data["build"])
            _sync_native_apk_version_files(root_dir, str(data.get("version", "2.5.4")), data["apk_build"])
            _write_version_json(root_dir, static_dir, data)

    if sync_assets_fn is not None:
        sync_assets_fn()
    else:
        sync_android_assets(root_dir=root_dir)
    android_dir = os.path.join(root_dir, "android")

    gradlew_bat = os.path.join(android_dir, "gradlew.bat")
    gradlew_sh = os.path.join(android_dir, "gradlew")
    if os.name == "nt" and os.path.exists(gradlew_bat):
        gradle_cmd = gradlew_bat
    elif os.name != "nt" and os.path.exists(gradlew_sh):
        gradle_cmd = gradlew_sh
    else:
        gradle_cmd = shutil.which("gradle")
    if not gradle_cmd:
        user_home = os.path.expanduser("~")
        ext = "gradle.bat" if os.name == "nt" else "gradle"
        candidates = glob.glob(os.path.join(user_home, ".gradle", "wrapper", "dists", "gradle-8.*", "*", "gradle-*", "bin", ext))
        if candidates:
            gradle_cmd = sorted(candidates)[-1]

    if not gradle_cmd:
        print("Error: Could not locate Gradle executable.")
        sys.exit(1)

    print(f"Building standalone Android release APK (debuggable=false) using {gradle_cmd}...")
    subprocess.run([gradle_cmd, "assembleRelease", "--console=plain"], cwd=android_dir, check=True)

    built_apk = os.path.join(android_dir, "app", "build", "outputs", "apk", "release", "app-release.apk")
    dest_apk = os.path.join(root_dir, "Timecard-Tracker.apk")
    if not os.path.exists(built_apk):
        raise FileNotFoundError(f"Expected built APK not found at {built_apk}")

    shutil.copy2(built_apk, dest_apk)
    apk_sha256 = compute_sha256(dest_apk)
    size_mb = os.path.getsize(dest_apk) / (1024 * 1024)
    print(f"\nSUCCESS! Standalone Android APK built at:\n  {dest_apk} ({size_mb:.2f} MB, sha256={apk_sha256})")

    if update_version_metadata and data:
        data["apk_sha256"] = apk_sha256
        _write_version_json(root_dir, static_dir, data)

    return apk_sha256


def purge_jsdelivr_cdn(repo: Optional[str] = None, root_dir: Optional[str] = None):
    """Purges fallback jsDelivr edge cache for version.json."""
    import urllib.request

    root_dir = root_dir or default_root_dir()
    v_path = os.path.join(root_dir, "version.json")
    ver = "2.5.4"
    if not repo and os.path.exists(v_path):
        try:
            with open(v_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
                repo = meta.get("github_repo")
                ver = meta.get("version", ver)
        except Exception:
            pass
    repo = repo or "solotreason/TvC"

    for url in (f"https://purge.jsdelivr.net/gh/{repo}@main/version.json",):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"TvC-Packer/{ver}"})
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                print(f"  Purged CDN cache: {url} (HTTP {resp.status})")
        except Exception as e:
            print(f"  Note: Could not purge {url}: {e}")


def pack_ota(
    version: Optional[str] = None,
    notes: Optional[str] = None,
    build_apk: bool = False,
    root_dir: Optional[str] = None,
    sync_assets_fn: Optional[Callable[[], None]] = None,
):
    """Packs static/ into static/ota_bundle.zip (optionally compiling Timecard-Tracker.apk) and updates version.json with SHA-256 digests."""
    root_dir = root_dir or default_root_dir()
    static_dir = os.path.join(root_dir, "static")
    v_path = os.path.join(root_dir, "version.json")

    data = {}
    if os.path.exists(v_path):
        try:
            with open(v_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}

    if version:
        data["version"] = version.strip()
    elif "version" not in data:
        data["version"] = "2.5.2"

    today_prefix = time.strftime("%Y%m%d")
    try:
        prev_build_int = int(data.get("build", 0))
    except Exception:
        prev_build_int = 0

    prev_build = str(prev_build_int) if prev_build_int > 0 else ""
    if prev_build.startswith(today_prefix):
        try:
            seq = int(prev_build[len(today_prefix):]) + 1
            candidate_build = int(f"{today_prefix}{seq:02d}")
        except Exception:
            candidate_build = int(f"{today_prefix}01")
    else:
        candidate_build = int(f"{today_prefix}01")

    data["build"] = max(candidate_build, prev_build_int + 1)

    if notes:
        data["release_notes"] = notes.strip()
    elif "release_notes" not in data:
        data["release_notes"] = "Performance improvements and bug fixes"

    data["github_repo"] = data.get("github_repo", "solotreason/TvC")
    data["ota_bundle_url"] = f"https://github.com/{data['github_repo']}/releases/latest/download/ota_bundle.zip"
    data["apk_url"] = f"https://github.com/{data['github_repo']}/releases/latest/download/Timecard-Tracker.apk"
    data["min_apk_version"] = data.get("min_apk_version", 1)

    apk_path = os.path.join(root_dir, "Timecard-Tracker.apk")
    if build_apk:
        data["apk_build"] = data["build"]
    else:
        data["apk_build"] = int(data.get("apk_build", data["build"]))
        if not data.get("apk_sha256") and os.path.exists(apk_path):
            data["apk_sha256"] = compute_sha256(apk_path)

    # Synchronize version, build numbers, and asset cache-busters in index.html, sw.js, and README.md
    index_html_path = os.path.join(static_dir, "index.html")
    if os.path.exists(index_html_path):
        with open(index_html_path, "r", encoding="utf-8") as f:
            html_txt = f.read()
        html_txt = re.sub(
            r'(<span[^>]*id="otaModalVersion"[^>]*>)v?[0-9.]+(</span>)',
            rf'\g<1>v{data["version"]}\g<2>',
            html_txt,
        )
        html_txt = re.sub(
            r'(<span[^>]*id="otaModalBuild"[^>]*>)[0-9]+(</span>)',
            rf'\g<1>{data["build"]}\g<2>',
            html_txt,
        )
        html_txt = re.sub(
            r'(<span[^>]*id="otaModalApkBuild"[^>]*>)[0-9]+(</span>)',
            rf'\g<1>{data["apk_build"]}\g<2>',
            html_txt,
        )
        html_txt = re.sub(
            r'(<span[^>]*id="sidebarVersionBadge"[^>]*>)v?[0-9.]+(</span>)',
            rf'\g<1>v{data["version"]}\g<2>',
            html_txt,
        )
        html_txt = re.sub(
            r'(/static/(?:tailwind\.css|styles\.css|icons\.js|modal_manager\.js|ota_cloud\.js|paychecks_ui\.js|android_bridge\.js|app\.js)\?v=)[0-9A-Za-z._-]+',
            rf'\g<1>{data["build"]}',
            html_txt,
        )
        with open(index_html_path, "w", encoding="utf-8") as f:
            f.write(html_txt)

    sw_js_path = os.path.join(static_dir, "sw.js")
    if os.path.exists(sw_js_path):
        with open(sw_js_path, "r", encoding="utf-8") as f:
            sw_txt = f.read()
        sw_txt = re.sub(
            r"const\s+CACHE_NAME\s*=\s*'[^']+';",
            f"const CACHE_NAME = 'tvc-timecard-b{data['build']}';",
            sw_txt,
        )
        with open(sw_js_path, "w", encoding="utf-8") as f:
            f.write(sw_txt)

    readme_path = os.path.join(root_dir, "README.md")
    if os.path.exists(readme_path):
        with open(readme_path, "r", encoding="utf-8") as f:
            readme_txt = f.read()
        readme_txt = re.sub(
            r'\*\*Version [0-9.]+ \(Build [0-9]+\)\*\*',
            f'**Version {data["version"]} (Build {data["build"]})**',
            readme_txt,
        )
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(readme_txt)

    if build_apk:
        _sync_native_apk_version_files(root_dir, data["version"], data["apk_build"])
        _write_version_json(root_dir, static_dir, data)
        data["apk_sha256"] = build_android_apk(
            update_version_metadata=False,
            root_dir=root_dir,
            sync_assets_fn=sync_assets_fn,
        )

    data["ota_sha256"] = ""
    _write_version_json(root_dir, static_dir, data)

    zip_dest = os.path.join(static_dir, "ota_bundle.zip")
    if os.path.exists(zip_dest):
        os.remove(zip_dest)

    with zipfile.ZipFile(zip_dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname in sorted(os.listdir(static_dir)):
            if fname.endswith(".zip"):
                continue
            fpath = os.path.join(static_dir, fname)
            if os.path.isfile(fpath):
                zf.write(fpath, arcname=fname)

    data["ota_sha256"] = compute_sha256(zip_dest)
    _write_version_json(root_dir, static_dir, data)
    if sync_assets_fn is not None:
        sync_assets_fn()
    else:
        sync_android_assets(root_dir=root_dir)

    size_kb = os.path.getsize(zip_dest) / 1024
    pkg_mode = "OTA + Native APK" if build_apk else "Web-Only OTA (Native APK preserved)"
    print(f"\n=======================================================")
    print(f"  {pkg_mode} Release Prepared Successfully!")
    print(f"  Version:       v{data['version']} (Build {data['build']}, APK Build {data['apk_build']})")
    print(f"  Release Notes: {data['release_notes']}")
    print(f"  Local Bundle:  {zip_dest} ({size_kb:.1f} KB, gitignored)")
    print(f"  OTA SHA-256:   {data['ota_sha256']}")
    if data.get("apk_sha256"):
        print(f"  APK SHA-256:   {data['apk_sha256']}")
    print(f"  Release URL:   https://github.com/{data['github_repo']}/releases/latest")
    print(f"-------------------------------------------------------")
    print(f"  Push to trigger GitHub Actions CI build & publish GitHub Release:")
    print(f"    git add .")
    print(f"    git commit -m \"Release v{data['version']} (build {data['build']})\"")
    print(f"    git push origin main")
    print(f"=======================================================\n")

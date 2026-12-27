"""
OTA release metadata & remote GitHub version check helpers for TvC - Timecard Viewer.
Strictly allowlists GitHub / jsDelivr hosts and validates redirects fail-closed.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

DEFAULT_REPO = "solotreason/TvC"
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ALLOWED_OTA_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "raw.githubusercontent.com",
    "cdn.jsdelivr.net",
})


def is_allowed_ota_url(url_str: str) -> bool:
    if not url_str or not isinstance(url_str, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url_str.strip())
    except Exception:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_OTA_HOSTS


def load_version_metadata(root_dir: str) -> dict:
    v_file = os.path.join(root_dir, "version.json")
    if os.path.exists(v_file):
        try:
            with open(v_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    raw_repo = str(data.get("github_repo") or DEFAULT_REPO).strip()
                    repo = raw_repo if GITHUB_REPO_RE.match(raw_repo) else DEFAULT_REPO
                    default_ota_url = f"https://github.com/{repo}/releases/latest/download/ota_bundle.zip"
                    default_apk_url = f"https://github.com/{repo}/releases/latest/download/Timecard-Tracker.apk"
                    ota_url = str(data.get("ota_bundle_url") or "").strip()
                    apk_url = str(data.get("apk_url") or "").strip()
                    if not is_allowed_ota_url(ota_url) or "raw.githubusercontent.com/" in ota_url:
                        data["ota_bundle_url"] = default_ota_url
                    if not is_allowed_ota_url(apk_url) or "raw.githubusercontent.com/" in apk_url:
                        data["apk_url"] = default_apk_url
                    return data
        except Exception:
            pass
    return {
        "version": "2.17.0",
        "build": 2026122001,
        "github_repo": DEFAULT_REPO,
        "ota_bundle_url": f"https://github.com/{DEFAULT_REPO}/releases/latest/download/ota_bundle.zip",
        "apk_url": f"https://github.com/{DEFAULT_REPO}/releases/latest/download/Timecard-Tracker.apk",
        "release_notes": "OTA Live Update Active",
    }


_ORIG_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def fetch_remote_ota_json(url: str, headers: dict, timeout: float = 4.0) -> Optional[dict]:
    current_url = url
    open_fn = _NO_REDIRECT_OPENER.open if urllib.request.urlopen is _ORIG_URLOPEN else urllib.request.urlopen
    for _ in range(5):
        if not is_allowed_ota_url(current_url):
            return None
        req = urllib.request.Request(current_url, headers=headers)
        try:
            with open_fn(req, timeout=timeout) as resp:
                final_url_getter = getattr(resp, "geturl", None)
                if callable(final_url_getter):
                    final_url = final_url_getter()
                    if final_url and not is_allowed_ota_url(final_url):
                        return None
                remote = json.loads(resp.read(65536).decode("utf-8"))
                return remote if isinstance(remote, dict) else None
        except urllib.error.HTTPError as http_err:
            try:
                if http_err.code in (301, 302, 303, 307, 308) and http_err.headers:
                    loc = http_err.headers.get("Location")
                    if loc:
                        current_url = urllib.parse.urljoin(current_url, loc.strip())
                        continue
                return None
            finally:
                try:
                    http_err.close()
                except Exception:
                    pass
        except Exception:
            return None
    return None


def check_remote_ota_updates(local_meta: dict) -> dict:
    """
    Read-only OTA update check against GitHub version metadata without mutating local files or state.
    """
    local_version = str(local_meta.get("version", "2.5.4"))
    try:
        local_build = int(local_meta.get("build", 0) or 0)
    except (TypeError, ValueError):
        local_build = 0
    try:
        local_apk_build = int(local_meta.get("apk_build", local_build) or local_build)
    except (TypeError, ValueError):
        local_apk_build = local_build

    raw_repo = str(local_meta.get("github_repo") or DEFAULT_REPO).strip()
    repo = raw_repo if GITHUB_REPO_RE.match(raw_repo) else DEFAULT_REPO

    ts = int(time.time() * 1000)
    candidate_urls = [
        f"https://github.com/{repo}/releases/latest/download/version.json?t={ts}",
        f"https://raw.githubusercontent.com/{repo}/main/version.json?t={ts}",
        f"https://cdn.jsdelivr.net/gh/{repo}@main/version.json?t={ts}",
    ]
    req_headers = {
        "User-Agent": f"TvC-Web/{local_version}",
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
    }
    default_ota_url = f"https://github.com/{repo}/releases/latest/download/ota_bundle.zip"
    default_apk_url = f"https://github.com/{repo}/releases/latest/download/Timecard-Tracker.apk"

    for url in candidate_urls:
        try:
            remote = fetch_remote_ota_json(url, req_headers, timeout=4.0)
            if not isinstance(remote, dict):
                continue
            remote_build = int(remote.get("build", 0) or 0)
            remote_apk_build = int(remote.get("apk_build", 0) or 0)
            apk_update_available = remote_apk_build > local_apk_build
            remote_ota_url = str(remote.get("ota_bundle_url") or "").strip()
            remote_apk_url = str(remote.get("apk_url") or "").strip()
            resolved_ota_url = remote_ota_url if is_allowed_ota_url(remote_ota_url) else default_ota_url
            resolved_apk_url = remote_apk_url if is_allowed_ota_url(remote_apk_url) else default_apk_url
            if remote_build > local_build:
                return {
                    "status": "OK",
                    "checked_remote": True,
                    "update_available": True,
                    "up_to_date": False,
                    "apk_update_available": apk_update_available,
                    "version": remote.get("version") or local_version,
                    "build": remote_build,
                    "apk_build": remote_apk_build,
                    "current_version": local_version,
                    "current_build": local_build,
                    "ota_bundle_url": resolved_ota_url,
                    "apk_url": resolved_apk_url,
                    "ota_sha256": remote.get("ota_sha256", ""),
                    "apk_sha256": remote.get("apk_sha256", ""),
                    "notes": remote.get("release_notes", ""),
                }
            return {
                "status": "OK",
                "checked_remote": True,
                "update_available": False,
                "up_to_date": True,
                "apk_update_available": apk_update_available,
                "apk_url": resolved_apk_url,
                "version": local_version,
                "build": local_build,
            }
        except Exception:
            continue

    return {
        "status": "OK",
        "checked_remote": False,
        "update_available": False,
        "up_to_date": True,
        "apk_update_available": False,
        "version": local_version,
        "build": local_build,
    }

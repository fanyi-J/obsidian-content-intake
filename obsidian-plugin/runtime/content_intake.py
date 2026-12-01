#!/usr/bin/env python3
"""Content Intake: evidence-backed local content library CLI.

This script intentionally uses only Python's standard library. Optional tools
such as yt-dlp are detected at runtime and never required for core capture.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import getpass
import hashlib
import html
import importlib.util
import io
import json
import mimetypes
from concurrent.futures import ThreadPoolExecutor
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from content_intake_analysis import analysis_output_contract, chunk_analysis_request, evidence_for_role, merge_analysis_event_payloads
from content_intake_adapters import normalize_adapter_result
from content_intake_html import Article
from content_intake_core import (
    build_content_markdown,
    build_evidence_index,
    frame_sample_interval,
    frame_sample_timestamps,
    validate_analysis_payload,
    visual_coverage_metrics,
)
from content_intake_models import (
    CAPABILITY_PROFILES,
    DEFAULT_CAPABILITY_PROFILE,
    DEFAULT_DISTRIBUTION,
    MODEL_PRESETS,
    ROLE_CAPABILITIES,
    capability_profile,
    capability_profile_allows_semantic_vision,
    capability_profile_name,
    call_openai_compatible,
    configure_model_profile,
    default_model_config,
    load_model_config,
    parse_structured_model_content,
    redact_model_secrets,
    required_analysis_roles,
    resolve_model_api_key,
    resolve_model_routes,
    write_model_config,
)


SCHEMA_VERSION = 1
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "spm",
    "fbclid",
    "gclid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "from",
    "share_from",
    "share_id",
    "spm_id_from",
    "vd_source",
    "bbid",
    "buvid",
    "share_medium",
    "share_plat",
    "share_session_id",
}
PLATFORM_PACKAGES = {
    "basic-web": ["generic-web", "wechat-official-account", "local-file"],
    "china-social": ["bilibili", "xiaohongshu", "douyin", "wechat-video-account"],
    "global-video": ["youtube", "tiktok", "web-video"],
    "full-media": ["media-transcription", "visual-frames", "ocr"],
}
DEFAULT_PACKAGES = ["basic-web", "china-social", "global-video", "full-media"]
BLOCKING_PLATFORM_STATES = {"disabled_by_user", "needs_login", "network_blocked", "tool_missing"}
UNREADY_PLATFORM_STATES = BLOCKING_PLATFORM_STATES | {"partial"}
INTERNAL_SIGNAL_NOTES = {"redirected-url-alias"}
TEST_URLS = {
    "basic_network": "https://example.com/",
    "wechat-official-account": "https://mp.weixin.qq.com/",
    "youtube": "https://www.youtube.com/",
    "bilibili": "https://www.bilibili.com/",
    "xiaohongshu": "https://www.xiaohongshu.com/",
    "douyin": "https://www.douyin.com/",
    "wechat-video-account": "https://weixin.qq.com/",
    "tiktok": "https://www.tiktok.com/",
}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
AUDIO_SUFFIXES = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg"}
MEDIA_SUFFIXES = VIDEO_SUFFIXES | AUDIO_SUFFIXES
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".avif"}
TEXT_EVIDENCE_SUFFIXES = {".txt", ".md", ".srt", ".vtt", ".ass"}
MANIFEST_EVIDENCE_SUFFIXES = {".json", ".m3u8", ".url", ".html", ".htm"}
SENSITIVE_EVIDENCE_SUFFIXES = {".har", ".cookie", ".cookies", ".log"}
OPTIONAL_HELPERS = {
    "wx_channels_download": {
        "aliases": ["wx_channels_download", "wx_channels_downloader"],
        "executable_names": ["wx_video_download", "wx_video_download_macos", "wx_video_download_macos_arm64", "wx_video_download_darwin_x86_64", "wx_video_download_darwin_arm64"],
        "repo": "https://github.com/ltaoo/wx_channels_download.git",
        "homepage": "https://github.com/ltaoo/wx_channels_download",
        "purpose": "WeChat Video Account local proxy/sniffer capture; import output with import-evidence.",
        "next_step": "Download a release binary matching this Mac, then run it once with sudo to install certificate/proxy support.",
    },
    "res_downloader": {
        "aliases": ["res-downloader", "resd-mini"],
        "executable_names": ["res-downloader", "resd-mini"],
        "repo": "https://github.com/putyy/res-downloader.git",
        "homepage": "https://github.com/putyy/res-downloader",
        "purpose": "Cross-platform proxy resource sniffer for Video Account, mini-programs, Douyin, Xiaohongshu, m3u8, and live streams.",
        "next_step": "Install a release build and start proxy capture before opening the target media.",
    },
    "douyin_tiktok_downloader": {
        "aliases": ["TikTokDownloader", "DouK-Downloader", "douyin-downloader"],
        "executable_names": ["main", "DouK-Downloader", "TikTokDownloader"],
        "repo": "https://github.com/JoeanAmier/TikTokDownloader.git",
        "homepage": "https://github.com/JoeanAmier/TikTokDownloader",
        "purpose": "Douyin/TikTok single-link and batch capture helper when yt-dlp is not enough.",
        "next_step": "Configure Douyin/TikTok cookies, then run the helper for links that yt-dlp cannot access.",
    },
}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def today() -> str:
    return dt.datetime.now().date().isoformat()


def week_id(value: dt.date | None = None) -> str:
    value = value or dt.datetime.now().date()
    year, week, _ = value.isocalendar()
    return f"{year}-W{week:02d}"


def sha256_text(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:length]


def event_id(event_type: str) -> str:
    return f"evt-{event_type}-{sha256_text(utc_now() + os.urandom(8).hex(), 16)}"


def relpath(path: Path, base: Path) -> str:
    return path.relative_to(base).as_posix()


def ensure_library(library: Path) -> None:
    (library / "events").mkdir(parents=True, exist_ok=True)
    (library / "blobs").mkdir(parents=True, exist_ok=True)
    (library / "items").mkdir(parents=True, exist_ok=True)
    (library / "config").mkdir(parents=True, exist_ok=True)
    (library / "profile").mkdir(parents=True, exist_ok=True)
    (library / "queues").mkdir(parents=True, exist_ok=True)
    (library / "weekly").mkdir(parents=True, exist_ok=True)
    events = library / "events" / "events.jsonl"
    if not events.exists():
        events.write_text("", encoding="utf-8")
    gitignore = library / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(
            "\n".join(
                [
                    ".secrets/",
                    "cookies/",
                    "browser-state/",
                    "*.cookie",
                    "*.cookies",
                    "*.har",
                    "*.mp4",
                    "*.mov",
                    "*.m4v",
                    "*.mkv",
                    "*.webm",
                    "*.mp3",
                    "*.wav",
                    "*.m4a",
                    "*.log",
                    "debug/",
                    ".venv/",
                    "tools/",
                    "",
                ]
            ),
            encoding="utf-8",
        )


def events_path(library: Path) -> Path:
    return library / "events" / "events.jsonl"


def append_event(library: Path, event_type: str, item_id: str, source_url: str, url_hash: str, payload: dict[str, Any]) -> dict[str, Any]:
    ensure_library(library)
    event = {
        "event_id": event_id(event_type),
        "timestamp": utc_now(),
        "type": event_type,
        "item_id": item_id,
        "source_url": source_url,
        "url_hash": url_hash,
        "payload": payload,
        "schema_version": SCHEMA_VERSION,
    }
    with events_path(library).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
    return event


def load_events(library: Path) -> list[dict[str, Any]]:
    path = events_path(library)
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def default_library_path() -> Path:
    return Path.home() / "Projects codex" / "20_long_projects" / "content-intake-material-library" / "library"


def config_path(library: Path) -> Path:
    return library / "config" / "capabilities.json"


def auth_config_path(library: Path) -> Path:
    return library / "config" / "capture-auth.json"


def setup_report_path(library: Path) -> Path:
    return library / "setup-report.md"


def setup_blockers_path(library: Path) -> Path:
    return library / "queues" / "setup-blockers.md"


def parse_csv_values(value: str | None, default: list[str]) -> list[str]:
    if value is None or not value.strip():
        return list(default)
    values: list[str] = []
    for part in value.split(","):
        item = part.strip()
        if item and item not in values:
            values.append(item)
    return values


def platforms_for_packages(packages: list[str]) -> list[str]:
    platforms: list[str] = []
    for package in packages:
        for platform in PLATFORM_PACKAGES.get(package, []):
            if platform not in platforms:
                platforms.append(platform)
    return platforms


def venv_executable_dir_name(platform_name: str) -> str:
    return "Scripts" if platform_name == "nt" else "bin"


def executable_candidate_names(command: str, platform_name: str) -> list[str]:
    names = [command]
    if platform_name == "nt" and not Path(command).suffix:
        names.extend([f"{command}.exe", f"{command}.cmd", f"{command}.bat"])
    return names


def library_tool_dirs(library: Path | None = None) -> list[Path]:
    if not library:
        return []
    candidates = [
        library / ".venv",
        library.parent / ".venv",
        library / "tools" / ".venv",
        library.parent / "tools" / ".venv",
    ]
    executable_dir = venv_executable_dir_name(os.name)
    return [path / executable_dir for path in candidates]


def find_executable(command: str, extra_dirs: list[Path] | None = None) -> str:
    executable = shutil.which(command)
    if executable:
        return executable
    for directory in extra_dirs or []:
        for name in executable_candidate_names(command, os.name):
            candidate = directory / name
            if candidate.exists() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)
    return ""


def load_capture_auth(library: Path | None) -> dict[str, Any]:
    if not library:
        return {}
    path = auth_config_path(library)
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def write_capture_auth(library: Path, auth: dict[str, Any]) -> None:
    ensure_library(library)
    auth_config_path(library).write_text(json.dumps(auth, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def update_capture_auth(
    library: Path,
    cookies_from_browser: str = "",
    cookies_file: str = "",
    clear: bool = False,
) -> dict[str, Any]:
    auth: dict[str, Any] = {} if clear else dict(load_capture_auth(library))
    yt_dlp_auth = dict(auth.get("yt_dlp") or {})
    if clear:
        yt_dlp_auth = {}
    if cookies_from_browser:
        yt_dlp_auth["cookies_from_browser"] = cookies_from_browser.strip()
        yt_dlp_auth.pop("cookies_file", None)
    if cookies_file:
        path = Path(cookies_file).expanduser()
        yt_dlp_auth["cookies_file"] = str(path)
        yt_dlp_auth.pop("cookies_from_browser", None)
    auth["schema_version"] = SCHEMA_VERSION
    auth["updated_at"] = utc_now()
    auth["yt_dlp"] = yt_dlp_auth
    write_capture_auth(library, auth)
    return auth


def yt_dlp_auth_config(library: Path | None = None) -> dict[str, Any]:
    auth = load_capture_auth(library)
    value = auth.get("yt_dlp") if isinstance(auth, dict) else {}
    return value if isinstance(value, dict) else {}


def yt_dlp_auth_args(library: Path | None = None) -> list[str]:
    auth = yt_dlp_auth_config(library)
    cookies_file = str(auth.get("cookies_file") or "").strip()
    if cookies_file:
        path = Path(cookies_file).expanduser()
        if path.exists():
            return ["--cookies", str(path)]
        return []
    cookies_from_browser = str(auth.get("cookies_from_browser") or "").strip()
    if cookies_from_browser:
        return ["--cookies-from-browser", cookies_from_browser]
    return []


def yt_dlp_auth_summary(library: Path | None = None) -> dict[str, Any]:
    auth = yt_dlp_auth_config(library)
    cookies_file = str(auth.get("cookies_file") or "").strip()
    cookies_from_browser = str(auth.get("cookies_from_browser") or "").strip()
    if cookies_file:
        path = Path(cookies_file).expanduser()
        return {
            "state": "ready" if path.exists() else "needs_login",
            "available": path.exists(),
            "mode": "cookies_file",
            "value": str(path),
            "error": "" if path.exists() else "Configured cookies file does not exist.",
        }
    if cookies_from_browser:
        return {
            "state": "ready",
            "available": True,
            "mode": "cookies_from_browser",
            "value": cookies_from_browser,
            "error": "",
        }
    return {
        "state": "partial",
        "available": False,
        "mode": "",
        "value": "",
        "error": "No yt-dlp cookie source configured. Login-gated platforms may need setup --cookies-from-browser chrome or --cookies-file.",
    }


def normalize_cookie_header(raw: str) -> tuple[str, list[str]]:
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    text = re.sub(r"[\r\n]+", " ", text)
    pairs: list[str] = []
    names: list[str] = []
    seen: set[str] = set()
    for part in text.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name or not value or name in seen:
            continue
        seen.add(name)
        names.append(name)
        pairs.append(f"{name}={value}")
    return "; ".join(pairs), names


def douyin_auth_config(library: Path | None = None) -> dict[str, Any]:
    auth = load_capture_auth(library)
    value = auth.get("douyin") if isinstance(auth, dict) else {}
    return value if isinstance(value, dict) else {}


def douyin_cookie_auth_summary(library: Path | None = None) -> dict[str, Any]:
    config = douyin_auth_config(library)
    cookie_header_file = str(config.get("cookie_header_file") or "").strip()
    if not cookie_header_file:
        return {
            "state": "partial",
            "available": False,
            "mode": "",
            "value": "",
            "cookie_name_count": 0,
            "missing_required_cookie_names": ["s_v_web_id", "odin_tt", "passport_csrf_token"],
            "error": "No Douyin F2 cookie header file configured.",
        }
    path = Path(cookie_header_file).expanduser()
    if not path.exists():
        return {
            "state": "needs_login",
            "available": False,
            "mode": "cookie_header_file",
            "value": str(path),
            "cookie_name_count": 0,
            "missing_required_cookie_names": ["s_v_web_id", "odin_tt", "passport_csrf_token"],
            "error": "Configured Douyin cookie header file does not exist.",
        }
    header, names = normalize_cookie_header(path.read_text(encoding="utf-8", errors="replace"))
    required_names = ["s_v_web_id", "odin_tt", "passport_csrf_token"]
    missing_required = [name for name in required_names if name not in names]
    return {
        "state": "ready" if header else "needs_login",
        "available": bool(header),
        "mode": "cookie_header_file",
        "value": str(path),
        "cookie_name_count": len(names),
        "has_s_v_web_id": "s_v_web_id" in names,
        "has_odin_tt": "odin_tt" in names,
        "has_passport_csrf_token": "passport_csrf_token" in names,
        "missing_required_cookie_names": missing_required,
        "error": "" if header else "Configured Douyin cookie header file is empty or invalid.",
    }


def update_douyin_cookie_header_auth(library: Path, cookie_header_file: Path, cookie_names: list[str]) -> dict[str, Any]:
    auth = dict(load_capture_auth(library))
    auth["schema_version"] = SCHEMA_VERSION
    auth["updated_at"] = utc_now()
    auth["douyin"] = {
        **dict(auth.get("douyin") or {}),
        "cookie_header_file": str(cookie_header_file),
        "cookie_name_count": len(cookie_names),
        "updated_at": utc_now(),
    }
    write_capture_auth(library, auth)
    return auth


def browser_profile_base(browser: str) -> Path:
    browser_key = browser.lower().strip()
    home = Path.home()
    if sys.platform == "darwin":
        mapping = {
            "chrome": home / "Library" / "Application Support" / "Google" / "Chrome",
            "chromium": home / "Library" / "Application Support" / "Chromium",
            "edge": home / "Library" / "Application Support" / "Microsoft Edge",
            "brave": home / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser",
        }
    elif os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        mapping = {
            "chrome": local / "Google" / "Chrome" / "User Data",
            "chromium": local / "Chromium" / "User Data",
            "edge": local / "Microsoft" / "Edge" / "User Data",
            "brave": local / "BraveSoftware" / "Brave-Browser" / "User Data",
        }
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
        mapping = {
            "chrome": config / "google-chrome",
            "chromium": config / "chromium",
            "edge": config / "microsoft-edge",
            "brave": config / "BraveSoftware" / "Brave-Browser",
        }
    return mapping.get(browser_key, Path())


def read_profile_display_name(profile_dir: Path) -> str:
    prefs = profile_dir / "Preferences"
    if not prefs.exists():
        return profile_dir.name
    try:
        data = json.loads(prefs.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return profile_dir.name
    profile = data.get("profile") if isinstance(data, dict) else {}
    name = str((profile or {}).get("name") or "").strip()
    return name or profile_dir.name


def cookie_name_snapshot(profile_dir: Path) -> dict[str, Any]:
    cookie_db = profile_dir / "Network" / "Cookies"
    if not cookie_db.exists():
        cookie_db = profile_dir / "Cookies"
    if not cookie_db.exists():
        return {"state": "missing", "path": "", "names": [], "host_count": 0, "error": "Cookies database not found."}
    names: set[str] = set()
    host_count = 0
    try:
        uri = f"file:{urllib.parse.quote(str(cookie_db))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            rows = conn.execute(
                """
                select host_key, name
                from cookies
                where host_key like '%douyin%'
                   or host_key like '%amemv%'
                   or name in ('s_v_web_id', 'odin_tt', 'passport_csrf_token')
                limit 500
                """
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"state": "unreadable", "path": str(cookie_db), "names": [], "host_count": 0, "error": str(exc)}
    for host, name in rows:
        if host:
            host_count += 1
        if name:
            names.add(str(name))
    return {
        "state": "readable",
        "path": str(cookie_db),
        "names": sorted(names),
        "host_count": host_count,
        "error": "",
    }


def browser_profile_snapshots(browser: str = "chrome", include_cookie_names: bool = True) -> list[dict[str, Any]]:
    base = browser_profile_base(browser)
    if not base or not base.exists():
        return []
    candidates = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        if child.name == "Default" or re.fullmatch(r"Profile \d+", child.name):
            candidates.append(child)
    profiles: list[dict[str, Any]] = []
    for profile_dir in sorted(candidates, key=lambda p: (p.name != "Default", p.name)):
        snapshot: dict[str, Any] = {
            "browser": browser,
            "profile": profile_dir.name,
            "display_name": read_profile_display_name(profile_dir),
            "path": str(profile_dir),
        }
        if include_cookie_names:
            snapshot["cookies"] = cookie_name_snapshot(profile_dir)
        profiles.append(snapshot)
    return profiles


def parse_netscape_cookies(path: Path) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    if not path.exists():
        return entries
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain, include_subdomains, cookie_path, secure, expires, name, value = parts
        entries.append(
            {
                "domain": domain,
                "include_subdomains": include_subdomains,
                "path": cookie_path,
                "secure": secure,
                "expires": expires,
                "name": name,
                "value": value,
                "raw": line,
            }
        )
    return entries


def is_douyin_cookie_entry(entry: dict[str, str]) -> bool:
    domain = entry.get("domain", "").lower()
    return "douyin.com" in domain or "amemv.com" in domain


def write_filtered_cookie_file(entries: list[dict[str, str]], output: Path) -> list[dict[str, str]]:
    filtered = [entry for entry in entries if is_douyin_cookie_entry(entry)]
    output.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Netscape HTTP Cookie File",
        "# Filtered Douyin cookies generated by content-intake. Do not commit this file.",
        *[entry["raw"] for entry in filtered],
        "",
    ]
    output.write_text("\n".join(lines), encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass
    return filtered


def cookie_header_from_entries(entries: list[dict[str, str]]) -> tuple[str, list[str]]:
    seen: set[str] = set()
    pairs: list[str] = []
    names: list[str] = []
    for entry in entries:
        name = entry.get("name", "")
        value = entry.get("value", "")
        if not name or not value or name in seen:
            continue
        seen.add(name)
        names.append(name)
        pairs.append(f"{name}={value}")
    return "; ".join(pairs), names


def redact_cookie_values(text: str, cookie_names: list[str] | None = None) -> str:
    redacted = text or ""
    for name in cookie_names or []:
        if not name:
            continue
        redacted = re.sub(rf"({re.escape(name)}=)[^;\s]+", r"\1[REDACTED]", redacted)
    redacted = re.sub(r"(?i)(cookie\s*[:=]\s*)[^\n]+", r"\1[REDACTED]", redacted)
    redacted = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", redacted)
    return redacted


def export_douyin_cookie_entries(
    library: Path,
    source_url: str,
    output_cookie_file: Path,
    cookies_from_browser: str = "",
    cookies_file: str = "",
) -> dict[str, Any]:
    secrets_dir = library / ".secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    try:
        secrets_dir.chmod(0o700)
    except OSError:
        pass

    auth = yt_dlp_auth_config(library)
    source_cookie_file = str(cookies_file or auth.get("cookies_file") or "").strip()
    source_cookie_header_file = str((douyin_auth_config(library).get("cookie_header_file") or "")).strip() if not cookies_file and not cookies_from_browser else ""
    browser_source = str(cookies_from_browser or auth.get("cookies_from_browser") or "chrome:Default").strip()
    tmp_cookie: Path | None = None
    export_error = ""
    entries: list[dict[str, str]] = []
    source_mode = "cookie_header_file" if source_cookie_header_file else ("cookies_file" if source_cookie_file else "cookies_from_browser")

    if source_cookie_header_file:
        header_path = Path(source_cookie_header_file).expanduser()
        cookie_header, cookie_names = normalize_cookie_header(header_path.read_text(encoding="utf-8", errors="replace") if header_path.exists() else "")
        required_names = ["s_v_web_id", "odin_tt", "passport_csrf_token"]
        missing_required = [name for name in required_names if name not in cookie_names]
        return {
            "status": "ready" if cookie_header else "failed",
            "error": "" if cookie_header else "Configured Douyin cookie header file is empty or missing.",
            "source_mode": source_mode,
            "source_value": str(header_path),
            "filtered_cookie_file": str(header_path),
            "filtered_cookie_count": 0,
            "cookie_header": cookie_header,
            "cookie_names": cookie_names,
            "has_s_v_web_id": "s_v_web_id" in cookie_names,
            "has_odin_tt": "odin_tt" in cookie_names,
            "has_passport_csrf_token": "passport_csrf_token" in cookie_names,
            "missing_required_cookie_names": missing_required,
            "yt_dlp_export_error": "",
            "entries": [],
            "filtered_entries": [],
        }
    if source_cookie_file:
        entries = parse_netscape_cookies(Path(source_cookie_file).expanduser())
    else:
        ytdlp_path = find_executable("yt-dlp", library_tool_dirs(library))
        if not ytdlp_path:
            return {
                "status": "failed",
                "error": "yt-dlp is required to export browser cookies for F2.",
                "source_mode": source_mode,
                "source_value": source_cookie_file or browser_source,
                "entries": [],
                "filtered_entries": [],
                "cookie_header": "",
                "cookie_names": [],
            }
        tmp_handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=secrets_dir,
            prefix="douyin-browser-cookies-",
            suffix=".tmp",
            delete=False,
        )
        tmp_cookie = Path(tmp_handle.name)
        tmp_handle.write("# Netscape HTTP Cookie File\n")
        tmp_handle.close()
        try:
            result = subprocess.run(
                [
                    ytdlp_path,
                    "--cookies-from-browser",
                    browser_source,
                    "--cookies",
                    str(tmp_cookie),
                    "--simulate",
                    "--no-download",
                    source_url,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            export_error = redact_cookie_values((result.stderr or result.stdout or "").strip()[-1200:])
            entries = parse_netscape_cookies(tmp_cookie)
        finally:
            try:
                if tmp_cookie and tmp_cookie.exists():
                    tmp_cookie.unlink()
            except OSError:
                pass

    filtered_entries = write_filtered_cookie_file(entries, output_cookie_file)
    cookie_header, cookie_names = cookie_header_from_entries(filtered_entries)
    required_names = ["s_v_web_id", "odin_tt", "passport_csrf_token"]
    missing_required = [name for name in required_names if name not in cookie_names]
    status = "ready" if cookie_header else "failed"
    error = "" if cookie_header else (export_error or "No Douyin cookies were exported from the configured source.")
    return {
        "status": status,
        "error": error,
        "source_mode": source_mode,
        "source_value": source_cookie_file or browser_source,
        "filtered_cookie_file": str(output_cookie_file),
        "filtered_cookie_count": len(filtered_entries),
        "cookie_header": cookie_header,
        "cookie_names": cookie_names,
        "has_s_v_web_id": "s_v_web_id" in cookie_names,
        "has_odin_tt": "odin_tt" in cookie_names,
        "has_passport_csrf_token": "passport_csrf_token" in cookie_names,
        "missing_required_cookie_names": missing_required,
        "yt_dlp_export_error": export_error,
        "entries": entries,
        "filtered_entries": filtered_entries,
    }


def f2_config_text(source_url: str, output_dir: Path, cookie_header: str) -> str:
    return "\n".join(
        [
            "douyin:",
            f"  url: {json.dumps(source_url, ensure_ascii=False)}",
            "  mode: one",
            f"  cookie: {json.dumps(cookie_header, ensure_ascii=False)}",
            f"  path: {json.dumps(str(output_dir), ensure_ascii=False)}",
            "  folderize: no",
            "  music: no",
            "  lyric: no",
            "  cover: yes",
            "  desc: yes",
            "  naming: '{create}_{desc}'",
            "  interval: all",
            "  timeout: 20",
            "  max_retries: 3",
            "  max_connections: 2",
            "  max_tasks: 1",
            "  max_counts: 1",
            "  page_counts: 1",
            "  languages: zh_CN",
            "",
        ]
    )


def run_f2_douyin_download(
    library: Path,
    source_url: str,
    item_id: str,
    output_root: Path,
    timeout: int = 600,
    cookies_from_browser: str = "",
    cookies_file: str = "",
) -> dict[str, Any]:
    f2_path = find_executable("f2", library_tool_dirs(library))
    output_root.mkdir(parents=True, exist_ok=True)
    run_manifest = output_root / "f2-run.json"
    if not f2_path:
        payload = {
            "status": "tool_missing",
            "error": "f2 CLI is not installed in PATH or the library/project virtualenv.",
            "output_root": str(output_root),
        }
        write_json(run_manifest, payload)
        return {**payload, "run_manifest": str(run_manifest)}

    secrets_dir = library / ".secrets"
    cookie_file = secrets_dir / f"douyin-f2-cookies-{sha256_text(item_id + today(), 8)}.txt"
    cookie_result = export_douyin_cookie_entries(
        library,
        source_url,
        cookie_file,
        cookies_from_browser=cookies_from_browser,
        cookies_file=cookies_file,
    )
    cookie_names = list(cookie_result.get("cookie_names") or [])
    if cookie_result.get("status") != "ready":
        payload = {
            "status": "auth_failed",
            "error": cookie_result.get("error", ""),
            "f2_path": f2_path,
            "output_root": str(output_root),
            "run_manifest": str(run_manifest),
            "cookie_source_mode": cookie_result.get("source_mode", ""),
            "cookie_name_count": len(cookie_names),
            "missing_required_cookie_names": cookie_result.get("missing_required_cookie_names", []),
        }
        write_json(run_manifest, payload)
        return payload

    config_path = secrets_dir / f"douyin-f2-config-{sha256_text(item_id + utc_now(), 10)}.yaml"
    config_path.write_text(f2_config_text(source_url, output_root, str(cookie_result.get("cookie_header") or "")), encoding="utf-8")
    try:
        config_path.chmod(0o600)
    except OSError:
        pass

    command = [f2_path, "dy", "-c", str(config_path)]
    env = os.environ.copy()
    env.setdefault("NO_COLOR", "1")
    started_at = utc_now()
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(output_root),
            env=env,
        )
        returncode = result.returncode
        stdout_tail = redact_cookie_values((result.stdout or "")[-3000:], cookie_names)
        stderr_tail = redact_cookie_values((result.stderr or "")[-3000:], cookie_names)
    except subprocess.TimeoutExpired as exc:
        returncode = -1
        stdout_tail = redact_cookie_values((exc.stdout or "")[-3000:] if isinstance(exc.stdout, str) else "", cookie_names)
        stderr_tail = redact_cookie_values((exc.stderr or "")[-3000:] if isinstance(exc.stderr, str) else str(exc), cookie_names)
    finally:
        try:
            config_path.unlink(missing_ok=True)
        except OSError:
            pass

    discovery = discover_external_evidence(output_root)
    media_count = len(discovery.get("media") or [])
    text_count = len(discovery.get("text") or [])
    manifest_count = len(discovery.get("manifest") or [])
    status = "saved" if media_count or text_count else "failed"
    payload = {
        "status": status,
        "error": "" if status == "saved" else (stderr_tail or stdout_tail or "F2 did not produce media or text evidence."),
        "started_at": started_at,
        "finished_at": utc_now(),
        "f2_path": f2_path,
        "command": [f2_path, "dy", "-c", "<secret-config>"],
        "returncode": returncode,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "output_root": str(output_root),
        "run_manifest": str(run_manifest),
        "media_count": media_count,
        "text_count": text_count,
        "manifest_count": manifest_count,
        "cookie_source_mode": cookie_result.get("source_mode", ""),
        "filtered_cookie_file": cookie_result.get("filtered_cookie_file", ""),
        "cookie_name_count": len(cookie_names),
        "has_s_v_web_id": cookie_result.get("has_s_v_web_id", False),
        "has_odin_tt": cookie_result.get("has_odin_tt", False),
        "has_passport_csrf_token": cookie_result.get("has_passport_csrf_token", False),
        "missing_required_cookie_names": cookie_result.get("missing_required_cookie_names", []),
    }
    write_json(run_manifest, payload)
    return payload


def f2_douyin_evidence_from_run(
    library: Path,
    blob_dir: Path,
    source_url: str,
    item_id: str,
    run: dict[str, Any],
    max_assets: int,
    title: str = "",
) -> dict[str, Any] | None:
    if run.get("status") != "saved":
        error_path = blob_dir / "f2-douyin-error.json"
        write_json(error_path, run)
        return None
    output_root = Path(str(run.get("output_root") or ""))
    if not output_root.exists():
        write_json(blob_dir / "f2-douyin-error.json", {**run, "error": "F2 output root does not exist."})
        return None
    evidence = capture_external_evidence_import(
        library,
        blob_dir,
        output_root,
        source_url,
        "douyin",
        title or item_id,
        max_assets,
    )
    evidence["capture_method"] = "f2_douyin_adapter"
    evidence["evidence_quality"] = f"f2_douyin_{evidence.get('evidence_quality') or 'external_import'}"
    evidence["capture_completeness"] = f"f2_douyin_{evidence.get('capture_completeness') or 'external_import'}"
    run_manifest = Path(str(run.get("run_manifest") or ""))
    run_manifest_rel = relpath(run_manifest, library) if run_manifest.exists() and run_manifest.is_relative_to(library) else str(run_manifest)
    evidence["f2_status"] = run.get("status", "")
    evidence["f2_output_root"] = str(output_root)
    evidence["f2_run_manifest"] = run_manifest_rel
    evidence["f2_cookie_source_mode"] = run.get("cookie_source_mode", "")
    evidence["platform_evidence"] = {
        **(evidence.get("platform_evidence") or {}),
        "f2_status": run.get("status", ""),
        "f2_output_root": str(output_root),
        "f2_run_manifest": run_manifest_rel,
        "f2_returncode": run.get("returncode"),
        "f2_media_count": run.get("media_count", 0),
        "f2_text_count": run.get("text_count", 0),
        "f2_manifest_count": run.get("manifest_count", 0),
        "f2_cookie_source_mode": run.get("cookie_source_mode", ""),
    }
    return evidence


def capture_f2_douyin_evidence(
    library: Path,
    blob_dir: Path,
    url: str,
    item_id: str,
    version: int,
    max_assets: int,
) -> dict[str, Any] | None:
    output_root = library / "queues" / "short-video-capture" / item_id / f"f2-v{version:03d}"
    run = run_f2_douyin_download(library, url, item_id, output_root)
    return f2_douyin_evidence_from_run(library, blob_dir, url, item_id, run, max_assets)


def command_check(command: str, args: list[str] | None = None, extra_dirs: list[Path] | None = None) -> dict[str, Any]:
    executable = find_executable(command, extra_dirs)
    if not executable:
        return {"state": "tool_missing", "available": False, "path": "", "version": "", "error": f"{command} not found on PATH"}
    version = ""
    error = ""
    try:
        result = subprocess.run(
            [executable] + (args or ["--version"]),
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
        version = (result.stdout or result.stderr or "").splitlines()[0][:180] if (result.stdout or result.stderr) else ""
        if result.returncode != 0:
            error = (result.stderr or result.stdout or "").strip()[:300]
    except Exception as exc:  # noqa: BLE001 - doctor should never crash on tool probing.
        error = str(exc)
    return {"state": "ready" if not error else "partial", "available": True, "path": executable, "version": version, "error": error}


def python_runtime_candidates(directory: Path, platform_name: str) -> list[Path]:
    names = ["python.exe", "python"] if platform_name == "nt" else ["python", "python3"]
    return [directory / name for name in names]


def module_check(module: str, library: Path | None = None, *, platform_name: str | None = None) -> dict[str, Any]:
    spec = importlib.util.find_spec(module)
    if spec:
        return {"state": "ready", "available": True, "module": module, "python": sys.executable, "error": ""}
    platform_name = platform_name or os.name
    venv_pythons = [candidate for directory in library_tool_dirs(library) for candidate in python_runtime_candidates(directory, platform_name)]
    for venv_python in venv_pythons:
        if not venv_python.exists():
            continue
        try:
            result = subprocess.run(
                [str(venv_python), "-c", f"import {module}"],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0:
                return {"state": "ready", "available": True, "module": module, "python": str(venv_python), "error": ""}
        except Exception as exc:  # noqa: BLE001
            return {"state": "partial", "available": False, "module": module, "python": str(venv_python), "error": str(exc)}
    return {"state": "tool_missing", "available": False, "module": module, "python": "", "error": f"Python module {module} is not installed"}


def python_with_module(module: str, library: Path | None = None, *, platform_name: str | None = None) -> str:
    if importlib.util.find_spec(module):
        return sys.executable
    platform_name = platform_name or os.name
    for directory in library_tool_dirs(library):
        for venv_python in python_runtime_candidates(directory, platform_name):
            if not venv_python.exists():
                continue
            try:
                result = subprocess.run(
                    [str(venv_python), "-c", f"import {module}"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except Exception:  # noqa: BLE001
                continue
            if result.returncode == 0:
                return str(venv_python)
    return ""


def fetch_check(url: str, timeout: int = 8) -> dict[str, Any]:
    try:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/json,*/*;q=0.8",
                "Range": "bytes=0-0",
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = str(getattr(response, "status", 200))
            return {"state": "ready", "url": response.geturl(), "status": status, "error": ""}
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403, 405, 429}:
            return {"state": "partial", "url": url, "status": str(exc.code), "error": f"HTTP {exc.code}; host reachable but restricted"}
        return {"state": "network_blocked", "url": url, "status": str(exc.code), "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001 - capture network reason for setup report.
        return {"state": "network_blocked", "url": url, "status": "", "error": str(exc)}


def browser_profile_check(*, platform_name: str | None = None) -> dict[str, Any]:
    platform_name = platform_name or os.name
    if platform_name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates = [
            local / "Google" / "Chrome" / "User Data",
            local / "Chromium" / "User Data",
            local / "Microsoft" / "Edge" / "User Data",
            local / "BraveSoftware" / "Brave-Browser" / "User Data",
        ]
    else:
        candidates = [
            Path.home() / "Library" / "Application Support" / "Google" / "Chrome",
            Path.home() / "Library" / "Application Support" / "Chromium",
            Path.home() / ".config" / "google-chrome",
            Path.home() / ".config" / "chromium",
        ]
    existing = [path for path in candidates if path.exists()]
    return {
        "state": "ready" if existing else "needs_login",
        "available": bool(existing),
        "paths": [str(path) for path in existing],
        "error": "" if existing else "No local browser profile was found. Login-gated platforms may need browser setup.",
    }


def sqlite_check() -> dict[str, Any]:
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("SELECT 1")
        conn.close()
        return {"state": "ready", "available": True, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"state": "tool_missing", "available": False, "error": str(exc)}


def external_tool_path(library: Path | None, names: list[str]) -> str:
    if not library:
        return ""
    candidates: list[Path] = []
    for name in names:
        candidates.extend(
            [
                library.parent / "tools" / name,
                library / "tools" / name,
                library.parent / name,
            ]
        )
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return ""


def helper_executable_path(root: str, names: list[str]) -> str:
    if not root:
        return ""
    root_path = Path(root)
    candidates: list[Path] = []
    for name in names:
        candidates.extend([root_path / name, root_path / "bin" / name, root_path / "dist" / name])
    for path in candidates:
        if path.exists() and os.access(path, os.X_OK):
            return str(path)
    for path in root_path.glob("**/*"):
        if path.is_file() and path.name in names and os.access(path, os.X_OK):
            return str(path)
    return ""


def helper_python_runtime_snapshot(name: str, root: str, library: Path | None) -> dict[str, Any]:
    if name != "douyin_tiktok_downloader" or not root:
        return {}
    root_path = Path(root)
    main_py = root_path / "main.py"
    if not main_py.exists():
        return {}
    python = python_with_module("gmssl", library) or python_with_module("httpx", library)
    required_modules = ["gmssl", "openpyxl", "qrcode", "httpx", "rich"]
    missing: list[str] = []
    if python:
        for module in required_modules:
            result = subprocess.run(
                [python, "-c", f"import {module}"],
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if result.returncode != 0:
                missing.append(module)
    settings_path = root_path / "Volume" / "settings.json"
    cookie_state = "unknown"
    cookie_tiktok_state = "unknown"
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            cookie_state = "configured" if str(settings.get("cookie") or "").strip() else "empty"
            cookie_tiktok_state = "configured" if str(settings.get("cookie_tiktok") or "").strip() else "empty"
        except json.JSONDecodeError:
            cookie_state = "invalid_settings_json"
            cookie_tiktok_state = "invalid_settings_json"
    encipher_path = root_path / "encipher.py"
    if not python:
        state = "source_configured"
        next_step = "Install Python dependencies from TikTokDownloader requirements.txt."
    elif missing:
        state = "source_configured"
        next_step = f"Install missing Python modules: {', '.join(missing)}."
    elif cookie_state != "configured":
        state = "runner_ready_needs_auth"
        next_step = "Write a user-authorized Douyin Cookie into the helper settings before expecting real Douyin downloads."
    elif not encipher_path.exists():
        state = "runner_ready_needs_encipher"
        next_step = "Add user-provided encipher.py if current Douyin/TikTok endpoints require fresh encrypted parameters."
    else:
        state = "python_runner_ready"
        next_step = "Run the helper for links yt-dlp cannot access, then import output with import-evidence."
    return {
        "state": state,
        "python": python,
        "entrypoint": str(main_py),
        "required_modules": required_modules,
        "missing_modules": missing,
        "settings_path": str(settings_path) if settings_path.exists() else "",
        "cookie_state": cookie_state,
        "cookie_tiktok_state": cookie_tiktok_state,
        "encipher_path": str(encipher_path) if encipher_path.exists() else "",
        "encipher_state": "configured" if encipher_path.exists() else "missing",
        "next_step": next_step,
    }


def external_downloader_snapshot(library: Path | None) -> dict[str, Any]:
    helpers = {}
    for name, meta in OPTIONAL_HELPERS.items():
        path = external_tool_path(library, list(meta["aliases"]))
        executable = helper_executable_path(path, list(meta.get("executable_names") or []))
        runtime = helper_python_runtime_snapshot(name, path, library)
        helpers[name] = {
            "purpose": meta["purpose"],
            "path": path,
            "executable": executable,
            "runtime": runtime,
            "homepage": meta["homepage"],
            "repo": meta["repo"],
            "next_step": meta.get("next_step", ""),
        }
    for info in helpers.values():
        if info.get("executable"):
            info["state"] = "executable_ready"
        elif (info.get("runtime") or {}).get("state") in {"python_runner_ready", "runner_ready_needs_auth", "runner_ready_needs_encipher"}:
            info["state"] = (info.get("runtime") or {}).get("state")
            info["next_step"] = (info.get("runtime") or {}).get("next_step") or info.get("next_step", "")
        elif info.get("path"):
            info["state"] = "source_configured"
        else:
            info["state"] = "not_configured"
    any_executable = any(info["state"] == "executable_ready" for info in helpers.values())
    any_runner = any(info["state"] in {"python_runner_ready", "runner_ready_needs_auth", "runner_ready_needs_encipher"} for info in helpers.values())
    any_source = any(info["state"] in {"executable_ready", "python_runner_ready", "runner_ready_needs_auth", "runner_ready_needs_encipher", "source_configured"} for info in helpers.values())
    return {
        "state": "executable_ready" if any_executable else ("python_runner_ready" if any_runner else ("source_configured" if any_source else "optional_not_configured")),
        "available": any_source,
        "helpers": helpers,
        "error": "" if any_source else "Optional downloader/sniffer helpers are not configured. Use import-evidence when their outputs are available.",
    }


def dependency_snapshot(skip_network: bool, library: Path | None = None) -> dict[str, Any]:
    extra_dirs = library_tool_dirs(library)
    xhs_root = xhs_downloader_root(library) if library else None
    external_helpers = external_downloader_snapshot(library)
    deps = {
        "python": {
            "state": "ready",
            "available": True,
            "executable": sys.executable,
            "version": sys.version.split()[0],
            "error": "",
        },
        "sqlite": sqlite_check(),
        "yt-dlp": command_check("yt-dlp", extra_dirs=extra_dirs),
        "f2": command_check("f2", ["--help"], extra_dirs),
        "yt_dlp_auth": yt_dlp_auth_summary(library),
        "douyin_cookie_auth": douyin_cookie_auth_summary(library),
        "ffmpeg": command_check("ffmpeg", ["-version"], extra_dirs),
        "tesseract": command_check("tesseract", ["--version"], extra_dirs),
        "youtube_transcript_api": module_check("youtube_transcript_api", library),
        "httpx": module_check("httpx", library),
        "rapidocr_onnxruntime": module_check("rapidocr_onnxruntime", library),
        "xhs_downloader": {
            "state": "ready" if xhs_root else "tool_missing",
            "available": bool(xhs_root),
            "path": str(xhs_root or ""),
            "error": "" if xhs_root else "XHS-Downloader not found under library.parent/tools or library/tools.",
        },
        "external_downloaders": external_helpers,
        "whisper": module_check("whisper", library),
        "faster_whisper": module_check("faster_whisper", library),
        "opencc": module_check("opencc", library),
        "translation_command": {
            "state": "ready" if translation_command_executable() else "tool_missing",
            "available": bool(translation_command_executable()),
            "error": "" if translation_command_executable() else "A safe executable-only CONTENT_INTAKE_TRANSLATE_COMMAND is not configured",
        },
        "browser_profile": browser_profile_check(),
    }
    deps["basic_network"] = (
        {"state": "skipped", "url": "", "status": "", "error": "Network checks skipped by user"}
        if skip_network
        else fetch_check(TEST_URLS["basic_network"])
    )
    return deps


def platform_entry(
    name: str,
    state: str,
    enabled: bool,
    reasons: list[str],
    checks: dict[str, Any] | None = None,
    readiness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    checks = checks or {}
    network = checks.get("network") if isinstance(checks.get("network"), dict) else {}
    real_link = checks.get("real_link") if isinstance(checks.get("real_link"), dict) else {}
    readiness_fields = {
        "tool_ready": state not in {"disabled_by_user", "tool_missing"},
        "network_reachable": network.get("state") in {"ready", "partial"},
        "real_link_verified": real_link.get("state") == "ready",
        "last_verified_at": str(real_link.get("last_verified_at") or real_link.get("verified_at") or ""),
    }
    readiness_fields.update(readiness or {})
    readiness_fields["tool_ready"] = bool(readiness_fields.get("tool_ready"))
    readiness_fields["network_reachable"] = bool(readiness_fields.get("network_reachable"))
    readiness_fields["real_link_verified"] = bool(readiness_fields.get("real_link_verified"))
    readiness_fields["last_verified_at"] = str(readiness_fields.get("last_verified_at") or "")
    if not readiness_fields["real_link_verified"]:
        readiness_fields["last_verified_at"] = ""

    local_deterministic = name in {"local-file", "media-transcription", "visual-frames", "ocr"}
    reasons = [reason for reason in reasons if reason]
    if not local_deterministic and state == "ready" and not readiness_fields["real_link_verified"]:
        state = "partial"
        reasons.append("No real source fixture has been verified on this machine.")
    return {
        "platform": name,
        "enabled": enabled,
        "state": state,
        "reasons": reasons,
        "checks": checks,
        "readiness": readiness_fields,
        "last_checked_at": utc_now(),
    }


def platform_network_state(platform: str, skip_network: bool) -> dict[str, Any]:
    test_key = "basic_network" if platform == "generic-web" else platform
    test_url = TEST_URLS.get(test_key, "")
    if skip_network or not test_url:
        return {"state": "skipped", "url": test_url, "status": "", "error": "Network check skipped"}
    return fetch_check(test_url)


def infer_platform_state(platform: str, deps: dict[str, Any], disabled: set[str], skip_network: bool) -> dict[str, Any]:
    if platform in disabled:
        return platform_entry(platform, "disabled_by_user", False, ["Platform was disabled during setup."])
    if platform == "local-file":
        return platform_entry(platform, "ready", True, ["Local file capture does not require network access."])

    network = platform_network_state(platform, skip_network)
    network_ok = network.get("state") in {"ready", "partial", "skipped"}
    ytdlp_ready = deps["yt-dlp"]["state"] in {"ready", "partial"}
    f2_ready = deps.get("f2", {}).get("state") in {"ready", "partial"}
    ffmpeg_ready = deps["ffmpeg"]["state"] in {"ready", "partial"}
    browser_ready = deps["browser_profile"]["state"] == "ready"
    ytdlp_auth_ready = deps.get("yt_dlp_auth", {}).get("state") == "ready"
    douyin_cookie_auth_ready = deps.get("douyin_cookie_auth", {}).get("state") == "ready"
    whisper_ready = deps["whisper"]["state"] == "ready" or deps["faster_whisper"]["state"] == "ready"
    opencc_ready = deps.get("opencc", {}).get("state") == "ready"
    translation_ready = deps.get("translation_command", {}).get("state") == "ready"
    transcript_ready = deps["youtube_transcript_api"]["state"] == "ready"
    rapidocr_ready = deps.get("rapidocr_onnxruntime", {}).get("state") == "ready"
    xhs_adapter_ready = (
        deps.get("xhs_downloader", {}).get("state") == "ready"
        and deps.get("httpx", {}).get("state") == "ready"
    )

    if platform in {"generic-web", "wechat-official-account"}:
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["Network access failed."], {"network": network})
        return platform_entry(platform, "ready", True, ["Public web capture can be attempted."], {"network": network})

    if platform == "youtube":
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["YouTube is not reachable from this environment."], {"network": network})
        if not ytdlp_ready and not transcript_ready:
            return platform_entry(platform, "tool_missing", True, ["Install yt-dlp or youtube-transcript-api before promising YouTube transcript capture."], {"network": network})
        if not ffmpeg_ready and not transcript_ready:
            return platform_entry(platform, "partial", True, ["Metadata/subtitles may work, but audio fallback needs ffmpeg."], {"network": network})
        return platform_entry(platform, "ready", True, ["YouTube metadata/subtitle capture can be attempted."], {"network": network})

    if platform == "bilibili":
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["Bilibili is not reachable from this environment."], {"network": network})
        if not ytdlp_ready:
            return platform_entry(
                platform,
                "partial",
                True,
                ["Bilibili public API metadata can be captured; install yt-dlp for subtitles, media metadata, and audio fallback."],
                {"network": network},
            )
        if not ffmpeg_ready:
            return platform_entry(platform, "partial", True, ["Bilibili metadata/subtitle capture can be attempted; audio fallback needs ffmpeg."], {"network": network})
        return platform_entry(platform, "ready", True, ["Bilibili metadata/subtitle/audio fallback path can be attempted."], {"network": network})

    if platform in {"tiktok", "web-video"}:
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["Video host is not reachable from this environment."], {"network": network})
        if not ytdlp_ready:
            return platform_entry(platform, "tool_missing", True, ["Install yt-dlp before promising video capture."], {"network": network})
        return platform_entry(platform, "ready", True, ["Video metadata/subtitle capture can be attempted."], {"network": network})

    if platform == "xiaohongshu":
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["Platform is not reachable from this environment."], {"network": network})
        if xhs_adapter_ready:
            return platform_entry(
                platform,
                "partial",
                True,
                [
                    "XHS-Downloader adapter is available for public structured detail, images, video URL capture, and ASR fallback.",
                    "Platform access can still change or require login/cookies, so do not promise universal full capture.",
                ],
                {"network": network, "xhs_downloader": deps.get("xhs_downloader"), "httpx": deps.get("httpx")},
            )
        if not browser_ready:
            return platform_entry(platform, "needs_login", True, ["This platform commonly needs a logged-in browser session."], {"network": network})
        return platform_entry(platform, "partial", True, ["Logged-in browser profile exists, but platform access is best-effort and may still require manual visibility."], {"network": network})

    if platform == "douyin":
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["Platform is not reachable from this environment."], {"network": network})
        if not ytdlp_ready and not f2_ready:
            return platform_entry(platform, "tool_missing", True, ["Install yt-dlp or F2 before promising Douyin video capture."], {"network": network, "f2": deps.get("f2")})
        if not ytdlp_auth_ready and not douyin_cookie_auth_ready:
            return platform_entry(
                platform,
                "partial",
                True,
                [
                    "Douyin capture usually needs a user-authorized cookie source.",
                    "Run setup with --cookies-from-browser chrome, --cookies-file, or configure a Douyin Network Cookie header before expecting yt-dlp/F2 capture.",
                ],
                {"network": network, "yt_dlp_auth": deps.get("yt_dlp_auth"), "douyin_cookie_auth": deps.get("douyin_cookie_auth"), "yt-dlp": deps.get("yt-dlp"), "f2": deps.get("f2")},
            )
        return platform_entry(
            platform,
            "partial",
            True,
            [
                "A cookie source is configured; capture will try yt-dlp first and F2 as the Douyin fallback.",
                "If browser-cookie decryption fails, configure a Douyin Network Cookie header with douyin-save-cookie-header.",
                "Real-link verification is still required before marking Douyin ready.",
            ],
            {"network": network, "yt_dlp_auth": deps.get("yt_dlp_auth"), "douyin_cookie_auth": deps.get("douyin_cookie_auth"), "yt-dlp": deps.get("yt-dlp"), "f2": deps.get("f2")},
        )

    if platform == "wechat-video-account":
        if not network_ok:
            return platform_entry(platform, "network_blocked", True, ["Platform is not reachable from this environment."], {"network": network})
        if not browser_ready:
            return platform_entry(platform, "needs_login", True, ["This platform commonly needs a logged-in browser session."], {"network": network})
        return platform_entry(platform, "partial", True, ["Logged-in browser profile exists, but platform access is best-effort and may still require manual visibility."], {"network": network})

    if platform == "media-transcription":
        if not ffmpeg_ready:
            return platform_entry(platform, "tool_missing", True, ["Install ffmpeg for audio extraction before ASR."], {"ffmpeg": deps["ffmpeg"]})
        if not whisper_ready:
            return platform_entry(platform, "tool_missing", True, ["Install whisper or faster-whisper for local transcription."], {"ffmpeg": deps["ffmpeg"]})
        if not opencc_ready or not translation_ready:
            notes = ["Local transcription works, but language post-processing is incomplete."]
            if not opencc_ready:
                notes.append("Install opencc-python-reimplemented so Chinese transcripts are normalized to Simplified Chinese.")
            if not translation_ready:
                notes.append("Configure CONTENT_INTAKE_TRANSLATE_COMMAND for English plus Simplified Chinese bilingual transcripts.")
            return platform_entry(
                platform,
                "partial",
                True,
                notes,
                {"ffmpeg": deps["ffmpeg"], "opencc": deps.get("opencc"), "translation_command": deps.get("translation_command")},
            )
        return platform_entry(
            platform,
            "ready",
            True,
            ["Local transcription, Simplified Chinese normalization, and English bilingual translation are available."],
            {"ffmpeg": deps["ffmpeg"], "opencc": deps.get("opencc"), "translation_command": deps.get("translation_command")},
        )

    if platform == "visual-frames":
        if not ffmpeg_ready:
            return platform_entry(platform, "tool_missing", True, ["Install ffmpeg for video keyframe extraction."], {"ffmpeg": deps["ffmpeg"]})
        return platform_entry(platform, "ready", True, ["Video frame extraction path is available."], {"ffmpeg": deps["ffmpeg"]})

    if platform == "ocr":
        if rapidocr_ready:
            return platform_entry(
                platform,
                "ready",
                True,
                ["RapidOCR ONNX Runtime is available for keyframe OCR."],
                {"rapidocr_onnxruntime": deps.get("rapidocr_onnxruntime")},
            )
        if deps["tesseract"]["state"] not in {"ready", "partial"}:
            return platform_entry(
                platform,
                "tool_missing",
                True,
                ["Install rapidocr-onnxruntime or tesseract for local OCR."],
                {"rapidocr_onnxruntime": deps.get("rapidocr_onnxruntime"), "tesseract": deps["tesseract"]},
            )
        return platform_entry(platform, "ready", True, ["Local OCR path is available."], {"tesseract": deps["tesseract"]})

    return platform_entry(platform, "partial", True, ["No specialized adapter is configured for this platform."])


def overall_capability_status(platforms: dict[str, Any]) -> str:
    if not platforms:
        return "installed_only"
    enabled = [platform for platform in platforms.values() if platform.get("enabled")]
    disabled = [platform for platform in platforms.values() if platform.get("state") == "disabled_by_user"]
    if any(platform.get("state") in {"tool_missing", "needs_login", "network_blocked"} for platform in enabled):
        return "blocked"
    if any(platform.get("state") == "partial" for platform in enabled):
        return "configured"
    if disabled and all(platform.get("state") == "ready" for platform in enabled):
        return "limited_ready"
    if enabled and all(platform.get("state") == "ready" for platform in enabled):
        return "capture_ready"
    return "configured"


def build_capabilities(library: Path, packages: list[str], disabled_platforms: list[str], skip_network: bool = False) -> dict[str, Any]:
    deps = dependency_snapshot(skip_network, library)
    selected = platforms_for_packages(packages)
    disabled = set(disabled_platforms)
    for platform in disabled_platforms:
        if platform not in selected:
            selected.append(platform)
    platforms = {platform: infer_platform_state(platform, deps, disabled, skip_network) for platform in selected}
    capabilities = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now(),
        "library": str(library),
        "selected_packages": packages,
        "disabled_platforms": sorted(disabled),
        "overall_status": overall_capability_status(platforms),
        "dependencies": deps,
        "platforms": platforms,
    }
    return capabilities


def write_capabilities(library: Path, capabilities: dict[str, Any]) -> None:
    ensure_library(library)
    config_path(library).write_text(json.dumps(capabilities, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    setup_report_path(library).write_text(render_setup_report(capabilities), encoding="utf-8")
    setup_blockers_path(library).write_text(render_setup_blockers(capabilities), encoding="utf-8")


def load_capabilities(library: Path) -> dict[str, Any]:
    path = config_path(library)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def render_setup_report(capabilities: dict[str, Any]) -> str:
    lines = [
        "# Content Intake Setup Report",
        "",
        f"Generated: {capabilities.get('generated_at', utc_now())}",
        f"Library: `{capabilities.get('library', '')}`",
        f"Overall status: `{capabilities.get('overall_status', 'installed_only')}`",
        "",
        "## Installed vs Capture Ready",
        "",
        "- `installed_only` means the skill files exist but capture has not been validated.",
        "- `capture_ready` means every enabled platform passed setup checks.",
        "- `limited_ready` means enabled platforms passed and some platforms were explicitly disabled.",
        "- `configured` means the library exists but at least one enabled platform is only partial.",
        "- `blocked` means at least one enabled platform is missing a required tool, login, or network path.",
        "",
        "## Platform Capabilities",
        "",
    ]
    platforms = capabilities.get("platforms") or {}
    if not platforms:
        lines.append("- No platform checks have been configured.")
    for name, info in sorted(platforms.items()):
        reasons = "; ".join(info.get("reasons") or []) or "none"
        lines.append(f"- `{name}`: `{info.get('state')}`; enabled={info.get('enabled')}; {reasons}")
    auth = ((capabilities.get("dependencies") or {}).get("yt_dlp_auth") or {})
    lines.extend(
        [
            "",
            "## Capture Auth",
            "",
            f"- `yt-dlp`: `{auth.get('state', 'partial')}`; mode={auth.get('mode') or 'none'}; {auth.get('error') or 'configured'}",
        ]
    )
    external = ((capabilities.get("dependencies") or {}).get("external_downloaders") or {})
    lines.extend(["", "## External Downloader / Sniffer Helpers", ""])
    lines.append(f"- overall: `{external.get('state', 'optional_not_configured')}`; {external.get('error') or 'configured'}")
    for name, info in sorted((external.get("helpers") or {}).items()):
        lines.append(
            f"- `{name}`: `{info.get('state')}`; "
            f"path={info.get('path') or 'not configured'}; "
            f"executable={info.get('executable') or 'not ready'}; "
            f"{info.get('purpose')}"
        )
        runtime = info.get("runtime") or {}
        if runtime:
            runtime_bits = [
                f"python={runtime.get('python') or 'not ready'}",
                f"cookie={runtime.get('cookie_state') or 'unknown'}",
                f"encipher={runtime.get('encipher_state') or 'unknown'}",
            ]
            missing = runtime.get("missing_modules") or []
            if missing:
                runtime_bits.append(f"missing_modules={','.join(missing)}")
            lines.append(f"  runtime: {'; '.join(runtime_bits)}")
        if info.get("next_step") and info.get("state") != "executable_ready":
            lines.append(f"  next: {info.get('next_step')}")
    lines.extend(["", "## Dependencies", ""])
    for name, info in sorted((capabilities.get("dependencies") or {}).items()):
        detail = info.get("version") or info.get("path") or info.get("error") or ""
        lines.append(f"- `{name}`: `{info.get('state')}` {detail}".rstrip())
    lines.extend(
        [
            "",
            "## User-Facing Installation Statement",
            "",
            installation_statement(capabilities),
            "",
        ]
    )
    return "\n".join(lines)


def render_setup_blockers(capabilities: dict[str, Any]) -> str:
    lines = ["# Setup Blockers", "", f"Generated: {utc_now()}", ""]
    blockers = [
        info
        for info in (capabilities.get("platforms") or {}).values()
        if info.get("enabled") and info.get("state") in UNREADY_PLATFORM_STATES
    ]
    if not blockers:
        lines.append("- No enabled platform blockers.")
    for info in blockers:
        reasons = "; ".join(info.get("reasons") or []) or "No reason recorded."
        lines.append(f"- `{info.get('platform')}` is `{info.get('state')}`: {reasons}")
    disabled = [
        info
        for info in (capabilities.get("platforms") or {}).values()
        if info.get("state") == "disabled_by_user"
    ]
    if disabled:
        lines.extend(["", "## Disabled By User", ""])
        for info in disabled:
            lines.append(f"- `{info.get('platform')}`")
    return "\n".join(lines) + "\n"


def installation_statement(capabilities: dict[str, Any]) -> str:
    overall = capabilities.get("overall_status", "installed_only")
    platforms = capabilities.get("platforms") or {}
    ready = sorted(name for name, info in platforms.items() if info.get("state") == "ready")
    disabled = sorted(name for name, info in platforms.items() if info.get("state") == "disabled_by_user")
    partial = sorted(name for name, info in platforms.items() if info.get("state") == "partial")
    blocked = sorted(
        name
        for name, info in platforms.items()
        if info.get("state") in {"tool_missing", "needs_login", "network_blocked"}
    )
    if overall in {"capture_ready", "limited_ready"}:
        statement = f"content-intake setup is complete. Ready platforms: {', '.join(ready) or 'none'}."
        if disabled:
            statement += f" Disabled by user: {', '.join(disabled)}."
        return statement
    if overall == "installed_only":
        return "content-intake is installed, but setup has not been completed. Run `setup` before promising capture readiness."
    return (
        "content-intake is installed but not fully capture-ready. "
        f"Ready: {', '.join(ready) or 'none'}. "
        f"Partial: {', '.join(partial) or 'none'}. "
        f"Blocked: {', '.join(blocked) or 'none'}."
    )


def platform_capability_key(platform: str) -> str:
    if platform in {
        "youtube",
        "bilibili",
        "xiaohongshu",
        "douyin",
        "tiktok",
        "wechat-video-account",
        "wechat-official-account",
        "local-file",
    }:
        return platform
    if platform == "local-file":
        return "local-file"
    return "generic-web"


def capability_for_capture(library: Path, platform: str) -> dict[str, Any]:
    capabilities = load_capabilities(library)
    platforms = capabilities.get("platforms") or {}
    key = platform_capability_key(platform)
    return dict(platforms.get(key) or {})


def extract_bvid(url: str) -> str:
    match = re.search(r"(BV[0-9A-Za-z]+)", url)
    return match.group(1) if match else ""


def extract_youtube_video_id(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        return parsed.path.strip("/").split("/")[0]
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    if query.get("v"):
        return query["v"]
    match = re.search(r"/(?:shorts|embed)/([^/?#]+)", parsed.path)
    return match.group(1) if match else ""


def extract_xhs_work_id(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    match = re.search(r"/(?:explore|discovery/item|user/profile/[^/]+)/([^/?#]+)", parsed.path)
    return match.group(1) if match else ""


def extract_wechat_sph_id(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    match = re.search(r"/sph/([^/?#]+)", parsed.path)
    if match:
        return match.group(1)
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    return query.get("id", "")


def extract_short_video_id(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    match = re.search(r"/video/([^/?#]+)", parsed.path)
    if match:
        return match.group(1)
    match = re.search(r"/note/([^/?#]+)", parsed.path)
    return match.group(1) if match else ""


def source_key_for_url(url: str) -> str:
    platform = detect_platform(url)
    if platform == "bilibili":
        bvid = extract_bvid(url)
        if bvid:
            return f"bilibili:{bvid}"
    if platform == "youtube":
        video_id = extract_youtube_video_id(url)
        if video_id:
            return f"youtube:{video_id}"
    if platform == "xiaohongshu":
        work_id = extract_xhs_work_id(url)
        if work_id:
            return f"xiaohongshu:{work_id}"
    if platform == "wechat-video-account":
        sph_id = extract_wechat_sph_id(url)
        if sph_id:
            return f"wechat-video-account:{sph_id}"
    if platform in {"douyin", "tiktok"}:
        video_id = extract_short_video_id(url)
        if video_id:
            return f"{platform}:{video_id}"
    return ""


def normalize_xhs_source_url(url: str) -> str:
    """Unwrap first-party login links without decoding signed query values twice."""
    for _ in range(4):
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not any(host == domain or host.endswith("." + domain)
                   for domain in ("rednote.com", "xiaohongshu.com")):
            break
        if parsed.path.rstrip("/") != "/login":
            break
        target = dict(urllib.parse.parse_qsl(parsed.query)).get("redirectPath", "")
        candidate = urllib.parse.urljoin(url, target)
        dest = urllib.parse.urlsplit(candidate)
        dest_host = (dest.hostname or "").lower()
        if not target or candidate == url or dest.scheme not in {"http", "https"}:
            break
        if not any(dest_host == domain or dest_host.endswith("." + domain)
                   for domain in ("rednote.com", "xiaohongshu.com")):
            break
        url = urllib.parse.urlunsplit(("https", dest.netloc, dest.path, dest.query, dest.fragment))
    return url


def canonicalize_url(raw_url: str) -> str:
    raw_url = normalize_xhs_source_url(raw_url.strip())
    if not raw_url:
        raise ValueError("URL is empty")
    path = Path(raw_url).expanduser()
    if path.exists():
        return path.resolve().as_uri()
    parsed = urllib.parse.urlsplit(raw_url)
    if not parsed.scheme:
        raw_url = "https://" + raw_url
        parsed = urllib.parse.urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if scheme in {"http", "https"} and netloc.endswith(":80"):
        netloc = netloc[:-3]
    if scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    kept = [
        (key, value)
        for key, value in query_pairs
        if key.lower() not in TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    query = urllib.parse.urlencode(sorted(kept), doseq=True)
    path_part = parsed.path or "/"
    if path_part != "/" and path_part.endswith("/"):
        path_part = path_part[:-1]
    return urllib.parse.urlunsplit((scheme, netloc, path_part, query, ""))


def detect_platform(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    suffix = Path(parsed.path).suffix.lower()
    if "mp.weixin.qq.com" in host:
        return "wechat-official-account"
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "bilibili.com" in host or "b23.tv" in host:
        return "bilibili"
    if any((parsed.hostname or "").lower() == domain or (parsed.hostname or "").lower().endswith("." + domain)
           for domain in ("xiaohongshu.com", "rednote.com", "xhslink.com", "xhslink.cn")):
        return "xiaohongshu"
    if "douyin.com" in host:
        return "douyin"
    if "tiktok.com" in host:
        return "tiktok"
    if "weixin.qq.com" in host or "channels.weixin.qq.com" in host:
        return "wechat-video-account"
    if suffix in MEDIA_SUFFIXES:
        return "web-video"
    if host:
        return host.replace("www.", "").split(":")[0].replace(".", "-")
    return "local-file"


def content_type_for(platform: str, metadata: dict[str, Any] | None = None) -> str:
    if metadata and metadata.get("_type") in {"video", "playlist"}:
        return "video"
    if platform in {"youtube", "bilibili", "douyin", "tiktok", "wechat-video-account", "web-video"}:
        return "video"
    if platform == "xiaohongshu":
        return "social-note"
    return "article"


def is_local_media_uri(uri: str) -> bool:
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme != "file":
        return False
    suffix = Path(urllib.request.url2pathname(parsed.path)).suffix.lower()
    return suffix in MEDIA_SUFFIXES


def is_remote_media_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    return Path(parsed.path).suffix.lower() in MEDIA_SUFFIXES


def local_media_content_type(path: Path) -> str:
    if path.suffix.lower() in AUDIO_SUFFIXES:
        return "audio"
    return "video"


def item_slug(platform: str, url_hash: str, date_value: str | None = None) -> str:
    date_value = date_value or today()
    safe_platform = re.sub(r"[^a-zA-Z0-9_-]+", "-", platform).strip("-").lower() or "source"
    return f"{safe_platform}-{date_value}-{url_hash[:8]}"


def item_dir_for(library: Path, slug: str, date_value: str | None = None) -> Path:
    date_value = date_value or today()
    return library / "items" / date_value / slug


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.skip_depth += 1
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "section", "article"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self.skip_depth:
            self.skip_depth -= 1
        if tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "section", "article"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        text = re.sub(r"\s+", " ", data).strip()
        if text:
            self.parts.append(text)

    def text(self) -> str:
        joined = " ".join(self.parts)
        joined = re.sub(r"\s*\n\s*", "\n", joined)
        joined = re.sub(r"[ \t]{2,}", " ", joined)
        joined = re.sub(r"\n{3,}", "\n\n", joined)
        return html.unescape(joined).strip()


def extract_semantic_article_text(value: str) -> str:
    """Prefer explicit article/main boundaries over full-page visible text."""
    candidates: list[str] = []
    for tag in ("article", "main"):
        pattern = re.compile(rf"<{tag}\b[^>]*>(.*?)</{tag}\s*>", flags=re.I | re.S)
        for match in pattern.finditer(value):
            extractor = TextExtractor()
            extractor.feed(match.group(1))
            candidate = extractor.text().strip()
            if candidate:
                candidates.append(candidate)
    return max(candidates, key=len) if candidates else ""


class HTMLFragmentExtractor(HTMLParser):
    """Extract visible text and image candidates from one element subtree."""

    BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "section", "article", "blockquote"}
    SKIP_TAGS = {"script", "style", "noscript"}
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, target_id: str) -> None:
        super().__init__()
        self.target_id = target_id
        self.active_depth = 0
        self.skip_depth = 0
        self.found = False
        self.parts: list[str] = []
        self.image_candidates: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = {key.lower(): value or "" for key, value in attrs}
        if not self.active_depth:
            if attrs_map.get("id") == self.target_id:
                self.active_depth = 1
                self.found = True
            return

        if tag not in self.VOID_TAGS:
            self.active_depth += 1
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "img":
            candidate = attrs_map.get("data-src") or attrs_map.get("data-original") or attrs_map.get("src")
            if candidate:
                self.image_candidates.append(candidate)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.active_depth or self.skip_depth:
            return
        attrs_map = {key.lower(): value or "" for key, value in attrs}
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "img":
            candidate = attrs_map.get("data-src") or attrs_map.get("data-original") or attrs_map.get("src")
            if candidate:
                self.image_candidates.append(candidate)

    def handle_endtag(self, tag: str) -> None:
        if not self.active_depth:
            return
        if tag in self.SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
        elif not self.skip_depth and tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        self.active_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self.active_depth or self.skip_depth:
            return
        text = re.sub(r"\s+", " ", data).strip()
        if text:
            self.parts.append(text)

    def text(self) -> str:
        joined = " ".join(self.parts)
        joined = re.sub(r"\s*\n\s*", "\n", joined)
        joined = re.sub(r"[ \t]{2,}", " ", joined)
        joined = re.sub(r"\n{3,}", "\n\n", joined)
        return html.unescape(joined).strip()


def extract_element_text(raw_html: str, element_id: str) -> str:
    extractor = HTMLFragmentExtractor(element_id)
    extractor.feed(raw_html)
    return extractor.text() if extractor.found else ""


def is_probable_image_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    suffix = Path(parsed.path).suffix.lower()
    if suffix in {".js", ".css", ".ico", ".woff", ".woff2", ".ttf", ".map"}:
        return False
    lowered = url.lower()
    return not any(token in lowered for token in {"pic_blank.gif", "spacer.gif", "1x1.gif"})


def extract_wechat_article_content(raw_html: str, base_url: str) -> tuple[str, list[str]]:
    article = Article(raw_html, base_url)
    return article.markdown(), article.images


def extract_wechat_account_name(raw_html: str) -> str:
    return extract_element_text(raw_html, "js_name")


def parse_embedded_json_object(raw_html: str, marker: str) -> dict[str, Any]:
    """Parse a JSON-like object assigned in an inline script.

    Xiaohongshu's SSR payload is JSON except for bare JavaScript values such as
    ``undefined``. Only replace those values at JSON value boundaries so text
    inside quoted strings remains untouched.
    """
    start = raw_html.find(marker)
    if start < 0:
        return {}
    start += len(marker)
    end = raw_html.find("</script>", start)
    if end < 0:
        return {}
    payload = raw_html[start:end].strip().rstrip(";")
    payload = re.sub(
        r"([:\[,])\s*(?:undefined|NaN|Infinity|-Infinity)(?=\s*[,}\]])",
        lambda match: f"{match.group(1)}null",
        payload,
    )
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def xiaohongshu_note_id(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    match = re.search(r"/(?:explore|discovery/item)/([^/?#]+)", path, flags=re.I)
    return match.group(1) if match else ""


def normalize_source_paragraphs(value: str) -> str:
    lines = [re.sub(r"[ \t]+$", "", line).replace("\t", "") for line in value.replace("\r\n", "\n").split("\n")]
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def format_epoch_milliseconds(value: Any) -> str:
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return ""
    if timestamp > 10_000_000_000:
        timestamp /= 1000.0
    try:
        return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return ""


def extract_xiaohongshu_note_detail(raw_html: str, source_url: str) -> dict[str, Any]:
    """Extract one public Xiaohongshu note from its SSR initial state."""
    state = parse_embedded_json_object(raw_html, "window.__INITIAL_STATE__=")
    note_store = state.get("note") if isinstance(state.get("note"), dict) else {}
    detail_map = note_store.get("noteDetailMap") if isinstance(note_store.get("noteDetailMap"), dict) else {}
    requested_id = xiaohongshu_note_id(source_url)
    entry = detail_map.get(requested_id) if requested_id else None
    if not isinstance(entry, dict) and detail_map:
        entry = next((value for value in detail_map.values() if isinstance(value, dict)), None)
    note = entry.get("note") if isinstance(entry, dict) and isinstance(entry.get("note"), dict) else {}
    note_id = str(note.get("noteId") or requested_id or "").strip()
    if not note or (requested_id and note_id and note_id != requested_id):
        return {}

    user = note.get("user") if isinstance(note.get("user"), dict) else {}
    image_urls: list[str] = []
    for image in note.get("imageList") or []:
        if not isinstance(image, dict):
            continue
        candidates = [str(image.get("urlDefault") or "")]
        info_list = image.get("infoList") if isinstance(image.get("infoList"), list) else []
        candidates.extend(
            str(info.get("url") or "")
            for info in info_list
            if isinstance(info, dict) and str(info.get("imageScene") or "").upper() == "WB_DFT"
        )
        candidates.extend([str(image.get("urlPre") or ""), str(image.get("url") or "")])
        candidate = next((value.strip() for value in candidates if value.strip()), "")
        if candidate.startswith("http://"):
            candidate = "https://" + candidate[len("http://") :]
        if is_probable_image_url(candidate) and candidate not in image_urls:
            image_urls.append(candidate)

    description = normalize_source_paragraphs(str(note.get("desc") or ""))
    return {
        "note_id": note_id,
        "title": str(note.get("title") or "").strip(),
        "author": str(user.get("nickname") or "").strip(),
        "description": description,
        "published_at": format_epoch_milliseconds(note.get("time") or note.get("lastUpdateTime")),
        "image_urls": image_urls,
    }


def first_match(text: str, patterns: list[str]) -> str:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if match:
            value = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip()
            if value:
                return value
    return ""


def extract_title(raw_html: str) -> str:
    return first_match(
        raw_html,
        [
            r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<meta[^>]+name=[\"']title[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<title[^>]*>(.*?)</title>",
            r"var\s+msg_title\s*=\s*[\"']([^\"']+)[\"']",
        ],
    )


def extract_author(raw_html: str) -> str:
    return first_match(
        raw_html,
        [
            r"<meta[^>]+name=[\"']author[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<meta[^>]+property=[\"']article:author[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"var\s+nickname\s*=\s*[\"']([^\"']+)[\"']",
        ],
    )


def extract_description(raw_html: str) -> str:
    return first_match(
        raw_html,
        [
            r"<meta[^>]+name=[\"']description[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<meta[^>]+property=[\"']og:description[\"'][^>]+content=[\"']([^\"']+)[\"']",
            r"<meta[^>]+itemprop=[\"']description[\"'][^>]+content=[\"']([^\"']+)[\"']",
        ],
    )


def extract_image_urls(raw_html: str, base_url: str) -> list[str]:
    urls: list[str] = []
    for match in re.finditer(r"(?:src|data-src|data-original)=[\"']([^\"']+)[\"']", raw_html, flags=re.I):
        candidate = html.unescape(match.group(1)).strip()
        if not candidate or candidate.startswith("data:"):
            continue
        absolute = urllib.parse.urljoin(base_url, candidate)
        if absolute not in urls:
            urls.append(absolute)
    for match in re.finditer(
        r"<meta[^>]+(?:property|name|itemprop)=[\"'](?:og:image|twitter:image|image)[\"'][^>]+content=[\"']([^\"']+)[\"']",
        raw_html,
        flags=re.I,
    ):
        candidate = html.unescape(match.group(1)).strip()
        if not candidate or candidate.startswith("data:"):
            continue
        absolute = urllib.parse.urljoin(base_url, candidate)
        if absolute not in urls:
            urls.append(absolute)
    return urls


def detect_access_challenge(text: str, title: str = "") -> str:
    combined = f"{title}\n{text}".lower()
    patterns = {
        "security_check": [
            "正在进行安全检测",
            "为保障您的访问安全",
            "security check",
            "checking your browser",
            "verify you are human",
        ],
        "captcha": ["captcha", "验证码", "人机验证", "滑动验证"],
        "login_wall": ["请登录", "登录后", "login required", "sign in to continue"],
        "access_denied": ["access denied", "访问被拒绝", "forbidden", "403"],
    }
    for challenge, terms in patterns.items():
        if any(term in combined for term in terms):
            return challenge
    return ""


def read_local_uri(uri: str) -> tuple[bytes, str, dict[str, str]]:
    parsed = urllib.parse.urlsplit(uri)
    path = Path(urllib.request.url2pathname(parsed.path))
    data = path.read_bytes()
    suffix = path.suffix.lower()
    content_type = "text/html" if suffix in {".html", ".htm"} else (
        "text/plain" if suffix in {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml"}
        else mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    )
    return data, uri, {"content-type": content_type, "status": "200"}


def fetch_url(url: str, timeout: int = 45) -> tuple[bytes, str, dict[str, str]]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "file":
        return read_local_uri(url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read()
        headers = {key.lower(): value for key, value in response.headers.items()}
        headers["status"] = str(getattr(response, "status", 200))
        return data, response.geturl(), headers


def decode_bytes(data: bytes, headers: dict[str, str]) -> str:
    content_type = headers.get("content-type", "")
    match = re.search(r"charset=([\w.-]+)", content_type, flags=re.I)
    declared = re.search(br'<meta[^>]+charset=[\"\']?([\w.-]+)', data[:4096], flags=re.I)
    encodings = ([declared.group(1).decode("ascii")] if declared else [])
    # UTF-8 is sometimes mislabeled ISO-8859-1 by web servers; prefer valid UTF-8.
    if match and match.group(1).lower() not in {"iso-8859-1", "latin-1", "windows-1252"}:
        encodings.insert(0, match.group(1))
    encodings.extend(["utf-8-sig", "gb18030"])
    if match:
        encodings.append(match.group(1))
    encodings.append("latin-1")
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def fetch_json(url: str, referer: str = "", timeout: int = 30) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/plain,*/*;q=0.8",
            "Referer": referer or url,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            text = raw.decode("utf-8", errors="replace")
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                parsed["_http_status"] = str(getattr(response, "status", 200))
                parsed["_final_url"] = response.geturl()
            return parsed if isinstance(parsed, dict) else {"value": parsed}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:2000]
        return {"_fetch_error": f"HTTP {exc.code}", "_http_status": str(exc.code), "_body": body}
    except Exception as exc:  # noqa: BLE001 - keep adapter failures as evidence.
        return {"_fetch_error": str(exc), "_http_status": ""}


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def format_timestamp(value: Any) -> str:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return ""
    return dt.datetime.fromtimestamp(timestamp).isoformat()


def run_ytdlp(url: str, output_path: Path, library: Path | None = None) -> dict[str, Any] | None:
    executable = find_executable("yt-dlp", library_tool_dirs(library))
    error_path = output_path.with_name("yt-dlp-error.json")
    auth_summary = yt_dlp_auth_summary(library)
    if not executable:
        write_json(error_path, {"url": url, "error": "yt-dlp not available", "auth": auth_summary})
        return None
    try:
        result = subprocess.run(
            [
                executable,
                "--dump-single-json",
                "--skip-download",
                "--no-warnings",
                *yt_dlp_auth_args(library),
                url,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        write_json(error_path, {"url": url, "error": str(exc), "auth": auth_summary})
        return None
    if result.returncode != 0 or not result.stdout.strip():
        write_json(
            error_path,
            {
                "url": url,
                "returncode": result.returncode,
                "stdout_tail": (result.stdout or "")[-2000:],
                "stderr_tail": (result.stderr or "")[-2000:],
                "auth": auth_summary,
            },
        )
        return None
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        write_json(error_path, {"url": url, "error": str(exc), "stdout_tail": result.stdout[-2000:], "auth": auth_summary})
        return None
    output_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return metadata


def download_assets(image_urls: list[str], asset_dir: Path, base_url: str, limit: int) -> list[dict[str, Any]]:
    asset_dir.mkdir(parents=True, exist_ok=True)
    def download_one(index_url):
        index, image_url = index_url
        parsed = urllib.parse.urlsplit(image_url)
        ext = Path(parsed.path).suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".avif"}:
            ext = ".jpg"
        file_name = f"image-{index:02d}{ext}"
        target = asset_dir / file_name
        try:
            request = urllib.request.Request(
                image_url,
                headers={"User-Agent": USER_AGENT, "Referer": base_url, "Accept": "image/*,*/*;q=0.8"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
                response_type = str(response.headers.get("content-type") or "").lower()
                image_signature = (
                    payload.startswith(b"\xff\xd8\xff")
                    or payload.startswith(b"\x89PNG\r\n\x1a\n")
                    or payload.startswith((b"GIF87a", b"GIF89a"))
                    or (payload.startswith(b"RIFF") and payload[8:12] == b"WEBP")
                    or payload.lstrip().startswith(b"<svg")
                )
                if not response_type.startswith("image/") and not image_signature:
                    raise ValueError(f"asset response is not an image: {response_type or 'unknown content type'}")
                if payload.startswith(b"\xff\xd8\xff"):
                    ext = ".jpg"
                elif payload.startswith(b"\x89PNG\r\n\x1a\n"):
                    ext = ".png"
                elif payload.startswith((b"GIF87a", b"GIF89a")):
                    ext = ".gif"
                elif payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
                    ext = ".webp"
                elif b"ftypavif" in payload[:32] or b"ftypavis" in payload[:32]:
                    ext = ".avif"
                elif payload.lstrip().startswith(b"<svg") or (payload.lstrip().startswith(b"<?xml") and b"<svg" in payload[:1024]):
                    ext = ".svg"
                else:
                    raise ValueError("asset bytes are not a supported image")
                target = asset_dir / f"image-{index:02d}{ext}"
                target.write_bytes(payload)
            return {"url": image_url, "path": target.name, "status": "saved"}
        except Exception as exc:  # noqa: BLE001 - keep failure evidence.
            return {"url": image_url, "path": "", "status": "failed", "error": str(exc)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(download_one, enumerate(image_urls[:limit], start=1)))


def download_media_asset(url: str, blob_dir: Path, file_name: str, referer: str, byte_limit: int = 260_000_000) -> dict[str, Any]:
    target = blob_dir / file_name
    try:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Referer": referer, "Accept": "*/*"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            content_length = response.headers.get("content-length")
            if content_length and int(content_length) > byte_limit:
                return {"url": url, "path": "", "status": "skipped", "error": f"media exceeds byte limit: {content_length}"}
            total = 0
            with target.open("wb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > byte_limit:
                        target.unlink(missing_ok=True)
                        return {"url": url, "path": "", "status": "skipped", "error": f"media exceeds byte limit: {byte_limit}"}
                    handle.write(chunk)
        return {"url": url, "path": target.name, "status": "saved", "bytes": target.stat().st_size}
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        return {"url": url, "path": "", "status": "failed", "error": str(exc)}


def xhs_downloader_root(library: Path) -> Path | None:
    plugin_tools_dir = os.environ.get("CONTENT_INTAKE_TOOLS_DIR", "").strip()
    candidates = [
        Path(plugin_tools_dir) / "XHS-Downloader",
        library.parent / "tools" / "XHS-Downloader",
        library / "tools" / "XHS-Downloader",
    ] if plugin_tools_dir else [
        library.parent / "tools" / "XHS-Downloader",
        library / "tools" / "XHS-Downloader",
    ]
    for candidate in candidates:
        if (candidate / "source").exists():
            return candidate
    return None


def xhs_downloader_python(library: Path) -> str:
    configured = os.environ.get("CONTENT_INTAKE_XHS_PYTHON", "").strip()
    if configured and Path(configured).exists():
        return configured
    return python_with_module("httpx", library)


def capture_xhs_downloader_evidence(library: Path, blob_dir: Path, url: str, max_assets: int) -> dict[str, Any] | None:
    tool_root = xhs_downloader_root(library)
    python = xhs_downloader_python(library)
    if tool_root is None or not python:
        return None
    output_path = blob_dir / "xhs-downloader.json"
    error_path = blob_dir / "xhs-downloader-error.json"
    secret_work_path = library / ".secrets" / "xhs-downloader"
    secret_work_path.mkdir(parents=True, exist_ok=True)
    code = r'''
import asyncio
import json
import sys
from pathlib import Path

tool_root, url, work_path = sys.argv[1:4]
sys.path.insert(0, tool_root)
from source import XHS

async def main():
    async with XHS(
        work_path=work_path,
        folder_name="Download",
        download_record=False,
        image_download=False,
        video_download=False,
        live_download=False,
        record_data=False,
        timeout=10,
        max_retry=2,
    ) as xhs:
        data = await xhs.extract(url, download=False)
        print("__CONTENT_INTAKE_JSON_START__")
        print(json.dumps(data, ensure_ascii=False))
        print("__CONTENT_INTAKE_JSON_END__")

asyncio.run(main())
'''
    try:
        result = subprocess.run(
            [python, "-c", code, str(tool_root), url, str(secret_work_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except Exception as exc:  # noqa: BLE001
        write_json(error_path, {"error": str(exc), "tool_root": str(tool_root)})
        return None
    output = result.stdout or ""
    match = re.search(r"__CONTENT_INTAKE_JSON_START__\s*(.*?)\s*__CONTENT_INTAKE_JSON_END__", output, flags=re.S)
    if result.returncode != 0 or not match:
        write_json(
            error_path,
            {
                "returncode": result.returncode,
                "stdout_tail": output[-3000:],
                "stderr_tail": (result.stderr or "")[-3000:],
                "tool_root": str(tool_root),
            },
        )
        return None
    try:
        records = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        write_json(error_path, {"error": str(exc), "stdout_tail": output[-3000:]})
        return None
    write_json(output_path, {"records": records, "tool_root": str(tool_root)})
    if not records:
        return None
    data = records[0] if isinstance(records, list) else records
    if not isinstance(data, dict) or not data.get("作品ID"):
        return None

    work_type = str(data.get("作品类型") or "")
    download_urls = [str(value) for value in (data.get("下载地址") or []) if value]
    image_urls = [value for value in download_urls if not re.search(r"\.(mp4|mov|m4v|webm)(?:\?|$)", value, flags=re.I)]
    video_urls = [value for value in download_urls if re.search(r"\.(mp4|mov|m4v|webm)(?:\?|$)", value, flags=re.I)]
    image_assets = download_assets(image_urls, blob_dir / "assets", url, len(image_urls))
    image_orders = [index for index, asset_url in enumerate(download_urls, start=1) if asset_url in image_urls]
    for asset, source_order in zip(image_assets, image_orders):
        asset["source_order"] = source_order
    media_assets: list[dict[str, Any]] = []
    video_orders = [index for index, asset_url in enumerate(download_urls, start=1) if asset_url in video_urls]
    for index, (video_url, source_order) in enumerate(zip(video_urls, video_orders), start=1):
        asset = download_media_asset(video_url, blob_dir, f"xhs-video-{index:02d}.mp4", url)
        asset["source_order"] = source_order
        media_assets.append(asset)
    assets = sorted(image_assets + media_assets, key=lambda asset: int(asset.get("source_order") or 0))
    missing_asset_count = sum(1 for asset in assets if asset.get("status") != "saved")

    title = str(data.get("作品标题") or data.get("作品ID") or "小红书作品")
    author = str(data.get("作者昵称") or "")
    description = str(data.get("作品描述") or "").strip()
    tags = str(data.get("作品标签") or "")
    raw_lines = [
        f"Title: {title}",
        "Platform: Xiaohongshu",
        f"Work ID: {data.get('作品ID') or ''}",
        f"Work type: {work_type}",
        f"Author: {author}",
        f"Author ID: {data.get('作者ID') or ''}",
        f"Published at: {data.get('发布时间') or ''}",
        f"Updated at: {data.get('最后更新时间') or ''}",
        f"Like count: {data.get('点赞数量') or ''}",
        f"Favorite count: {data.get('收藏数量') or ''}",
        f"Comment count: {data.get('评论数量') or ''}",
        f"Share count: {data.get('分享数量') or ''}",
        f"Tags: {tags}",
        "",
        "Description:",
        description or "pending",
    ]
    if download_urls:
        raw_lines.extend(["", "Download URLs:"])
        raw_lines.extend(f"- {value}" for value in download_urls)
    raw_path = blob_dir / "raw.md"
    raw_text = "\n".join(raw_lines).strip() + "\n"
    raw_path.write_text(raw_text, encoding="utf-8")
    evidence = {
        "final_url": str(data.get("作品链接") or url),
        "canonical_url": canonicalize_url(url),
        "platform": "xiaohongshu",
        "title": title,
        "author": author,
        "description": description,
        "published_at": str(data.get("发布时间") or ""),
        "content_type": "video" if "视频" in work_type or video_urls else "social-note",
        "content_hash": sha256_text(raw_text, 16),
        "status": "200",
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(output_path, library),
        "raw_text_path": relpath(raw_path, library),
        "asset_count": sum(1 for asset in assets if asset.get("status") == "saved"),
        "assets": assets,
        "missing_asset_count": missing_asset_count,
        "yt_dlp_path": "",
        "yt_dlp_available": False,
        "text_chars": len(raw_text),
        "source_key": f"xiaohongshu:{data.get('作品ID')}",
        "evidence_quality": "xhs_downloader_structured_detail" + ("_partial_assets" if missing_asset_count else ""),
        "capture_completeness": "structured_detail_description_download_urls_assets" + ("_partial" if missing_asset_count else ""),
        "platform_evidence": {
            "work_id": data.get("作品ID"),
            "work_type": work_type,
            "xhs_downloader_path": relpath(output_path, library),
            "download_url_count": len(download_urls),
            "media_asset_count": len(media_assets),
            "missing_asset_count": missing_asset_count,
        },
    }
    evidence["image_paths"] = resolve_saved_image_paths(library, blob_dir, image_assets)
    evidence["image_count"] = len(evidence["image_paths"])
    evidence = enrich_static_image_evidence(library, evidence)
    saved_media = next((asset for asset in media_assets if asset.get("status") == "saved" and asset.get("path")), None)
    if saved_media:
        media_path = blob_dir / str(saved_media["path"])
        if media_transcription_ready(library):
            transcript = transcribe_with_faster_whisper(library, media_path, blob_dir)
            transcript["path"] = relpath(media_path, library)
            evidence = merge_transcript_into_evidence(library, evidence, {**transcript, "transcript_status": transcript.get("status")})
        frames = extract_keyframes_from_video(library, blob_dir, media_path, "xhs")
        evidence = enrich_visual_evidence(library, blob_dir, evidence, frames)
    return evidence


def capture_local_media_evidence(library: Path, blob_dir: Path, uri: str, max_assets: int) -> dict[str, Any] | None:
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme != "file":
        return None
    source_path = Path(urllib.request.url2pathname(parsed.path))
    if not source_path.exists() or not is_local_media_uri(uri):
        return None
    media_type = local_media_content_type(source_path)
    target = blob_dir / f"local-media{source_path.suffix.lower()}"
    if source_path.resolve() != target.resolve():
        shutil.copy2(source_path, target)
    stat = target.stat()
    raw_path = blob_dir / "raw.md"
    raw_lines = [
        f"Title: {source_path.stem}",
        "Platform: local-file",
        f"Original path: {source_path}",
        f"Stored media: {target.name}",
        f"Media type: {media_type}",
        f"File size bytes: {stat.st_size}",
        f"Modified at: {dt.datetime.fromtimestamp(stat.st_mtime).isoformat()}",
    ]
    raw_text = "\n".join(raw_lines).strip() + "\n"
    raw_path.write_text(raw_text, encoding="utf-8")
    evidence = {
        "final_url": uri,
        "canonical_url": uri,
        "platform": "local-file",
        "title": source_path.stem,
        "author": "",
        "content_type": media_type,
        "content_hash": sha256_text(f"{source_path.resolve()}:{stat.st_size}:{stat.st_mtime}", 16),
        "status": "200",
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(target, library),
        "raw_text_path": relpath(raw_path, library),
        "asset_count": 0,
        "assets": [{"url": uri, "path": target.name, "status": "saved", "bytes": stat.st_size}],
        "yt_dlp_path": "",
        "yt_dlp_available": False,
        "text_chars": len(raw_text),
        "source_key": f"local-media:{sha256_text(str(source_path.resolve()), 12)}",
        "evidence_quality": "local_media_file",
        "capture_completeness": "local_media_metadata",
    }
    if media_transcription_ready(library):
        transcript = transcribe_with_faster_whisper(library, target, blob_dir)
        transcript["path"] = relpath(target, library)
        evidence = merge_transcript_into_evidence(library, evidence, {**transcript, "transcript_status": transcript.get("status")})
    if media_type == "video":
        frames = extract_keyframes_from_video(library, blob_dir, target, "local")
        evidence = enrich_visual_evidence(library, blob_dir, evidence, frames)
    return evidence


def discover_external_evidence(path: Path) -> dict[str, Any]:
    candidates = [path] if path.is_file() else [item for item in path.rglob("*") if item.is_file()]
    files: list[dict[str, Any]] = []
    for file_path in candidates:
        suffix = file_path.suffix.lower()
        try:
            stat = file_path.stat()
        except OSError:
            continue
        kind = "other"
        if suffix in MEDIA_SUFFIXES:
            kind = "media"
        elif suffix in TEXT_EVIDENCE_SUFFIXES:
            kind = "text"
        elif suffix in MANIFEST_EVIDENCE_SUFFIXES:
            kind = "manifest"
        elif suffix in SENSITIVE_EVIDENCE_SUFFIXES:
            kind = "sensitive"
        files.append(
            {
                "path": str(file_path),
                "name": file_path.name,
                "suffix": suffix,
                "kind": kind,
                "bytes": stat.st_size,
                "modified_at": dt.datetime.fromtimestamp(stat.st_mtime).isoformat(),
            }
        )
    media = [item for item in files if item["kind"] == "media"]
    media.sort(key=lambda item: (int(item["bytes"]), item["path"]), reverse=True)
    text = [item for item in files if item["kind"] == "text"]
    text.sort(key=lambda item: (int(item["bytes"]), item["path"]), reverse=True)
    manifest = [item for item in files if item["kind"] == "manifest"]
    manifest.sort(key=lambda item: (int(item["bytes"]), item["path"]), reverse=True)
    sensitive = [item for item in files if item["kind"] == "sensitive"]
    return {
        "root": str(path),
        "is_dir": path.is_dir(),
        "file_count": len(files),
        "media": media,
        "text": text,
        "manifest": manifest,
        "sensitive": sensitive,
        "other_count": len([item for item in files if item["kind"] == "other"]),
    }


def copy_external_sidecar_files(library: Path, blob_dir: Path, discovery: dict[str, Any], max_files: int = 20, max_bytes: int = 2_000_000) -> list[dict[str, Any]]:
    sidecar_dir = blob_dir / "external-sidecars"
    copied: list[dict[str, Any]] = []
    for item in [*(discovery.get("text") or []), *(discovery.get("manifest") or [])][:max_files]:
        source = Path(str(item.get("path") or ""))
        if not source.exists() or source.suffix.lower() in SENSITIVE_EVIDENCE_SUFFIXES:
            continue
        size = int(item.get("bytes") or 0)
        if size > max_bytes:
            copied.append({"name": source.name, "status": "skipped_large", "bytes": size})
            continue
        sidecar_dir.mkdir(parents=True, exist_ok=True)
        target = sidecar_dir / source.name
        if target.exists():
            target = sidecar_dir / f"{source.stem}-{sha256_text(str(source), 6)}{source.suffix}"
        try:
            shutil.copy2(source, target)
        except OSError as exc:
            copied.append({"name": source.name, "status": "failed", "error": str(exc), "bytes": size})
            continue
        copied.append({"name": source.name, "status": "saved", "path": relpath(target, library), "bytes": size})
    return copied


def read_external_text_summary(items: list[dict[str, Any]], max_chars: int = 12000) -> str:
    chunks: list[str] = []
    remaining = max_chars
    for item in items:
        if remaining <= 0:
            break
        path = Path(str(item.get("path") or ""))
        if not path.exists() or path.suffix.lower() in SENSITIVE_EVIDENCE_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        excerpt = text[:remaining]
        chunks.append(f"## {path.name}\n\n{excerpt.strip()}")
        remaining -= len(excerpt)
    return "\n\n".join(chunks).strip()


def capture_external_evidence_import(
    library: Path,
    blob_dir: Path,
    evidence_path: Path,
    source_url: str,
    platform: str,
    title: str,
    max_assets: int,
) -> dict[str, Any]:
    discovery = discover_external_evidence(evidence_path)
    write_json(blob_dir / "external-evidence-manifest.json", discovery)
    sidecars = copy_external_sidecar_files(library, blob_dir, discovery)
    selected_media = (discovery.get("media") or [None])[0]

    evidence: dict[str, Any] | None = None
    if selected_media:
        media_path = Path(str(selected_media.get("path") or ""))
        evidence = capture_local_media_evidence(library, blob_dir, media_path.as_uri(), max_assets)

    imported_text = read_external_text_summary([*(discovery.get("text") or []), *(discovery.get("manifest") or [])])
    if evidence:
        raw_path = blob_dir / "raw.md"
        existing = raw_path.read_text(encoding="utf-8") if raw_path.exists() else ""
        lines = [
            existing.strip(),
            "",
            "External evidence import:",
            f"- Source URL: {source_url}",
            f"- Import root: {evidence_path}",
            f"- Selected media: {selected_media.get('name') if selected_media else ''}",
            f"- Sidecar files saved: {len([item for item in sidecars if item.get('status') == 'saved'])}",
        ]
        if imported_text:
            lines.extend(["", "External text/manifest excerpts:", imported_text])
        raw_text = "\n".join(line for line in lines if line is not None).strip() + "\n"
        raw_path.write_text(raw_text, encoding="utf-8")
        evidence["raw_text_path"] = relpath(raw_path, library)
        evidence["text_chars"] = len(raw_text)
        evidence["content_hash"] = sha256_text(raw_text, 16)
        evidence["source_path"] = relpath(blob_dir / "external-evidence-manifest.json", library)
        evidence["evidence_quality"] = f"external_import_{evidence.get('evidence_quality') or 'local_evidence'}"
        evidence["capture_completeness"] = f"external_import_{evidence.get('capture_completeness') or 'metadata'}"
        evidence["assets"] = list(evidence.get("assets") or []) + sidecars
        evidence["asset_count"] = len([asset for asset in evidence["assets"] if asset.get("status") == "saved"])
    else:
        raw_path = blob_dir / "raw.md"
        raw_lines = [
            f"Title: {title or evidence_path.stem}",
            f"Platform: {platform}",
            f"Source URL: {source_url}",
            f"External evidence root: {evidence_path}",
            f"Files discovered: {discovery.get('file_count')}",
            f"Media files discovered: {len(discovery.get('media') or [])}",
            f"Text files discovered: {len(discovery.get('text') or [])}",
            f"Manifest files discovered: {len(discovery.get('manifest') or [])}",
            f"Sensitive files skipped: {len(discovery.get('sensitive') or [])}",
        ]
        if imported_text:
            raw_lines.extend(["", "External text/manifest excerpts:", imported_text])
        raw_text = "\n".join(raw_lines).strip() + "\n"
        raw_path.write_text(raw_text, encoding="utf-8")
        evidence = {
            "final_url": source_url,
            "canonical_url": canonicalize_url(source_url) if source_url else "",
            "platform": platform,
            "title": title or evidence_path.stem,
            "author": "",
            "content_type": "article" if imported_text else content_type_for(platform),
            "content_hash": sha256_text(raw_text, 16),
            "status": "200" if imported_text else "",
            "blob_dir": relpath(blob_dir, library),
            "source_path": relpath(blob_dir / "external-evidence-manifest.json", library),
            "raw_text_path": relpath(raw_path, library),
            "asset_count": len([asset for asset in sidecars if asset.get("status") == "saved"]),
            "assets": sidecars,
            "yt_dlp_path": "",
            "yt_dlp_available": False,
            "text_chars": len(raw_text),
            "source_key": source_key_for_url(source_url) if source_url else f"external:{sha256_text(str(evidence_path), 12)}",
            "evidence_quality": "external_import_text_manifest" if imported_text else "external_import_manifest_only",
            "capture_completeness": "external_text_manifest" if imported_text else "external_manifest_only",
        }

    evidence["final_url"] = source_url or evidence.get("final_url", "")
    evidence["canonical_url"] = canonicalize_url(source_url) if source_url else evidence.get("canonical_url", "")
    evidence["platform"] = platform
    evidence["title"] = title or str(evidence.get("title") or evidence_path.stem)
    evidence["source_key"] = source_key_for_url(source_url) if source_url else str(evidence.get("source_key") or "")
    evidence["capture_method"] = "external_evidence_import"
    evidence["external_evidence_root"] = str(evidence_path)
    evidence["platform_evidence"] = {
        **(evidence.get("platform_evidence") or {}),
        "external_evidence_manifest": relpath(blob_dir / "external-evidence-manifest.json", library),
        "external_evidence_root": str(evidence_path),
        "external_media_count": len(discovery.get("media") or []),
        "external_text_count": len(discovery.get("text") or []),
        "external_manifest_count": len(discovery.get("manifest") or []),
        "external_sensitive_skipped": len(discovery.get("sensitive") or []),
        "external_selected_media": selected_media.get("name") if selected_media else "",
    }
    return evidence


def capture_remote_media_evidence(library: Path, blob_dir: Path, url: str, max_assets: int) -> dict[str, Any] | None:
    if not is_remote_media_url(url):
        return None
    parsed = urllib.parse.urlsplit(url)
    suffix = Path(parsed.path).suffix.lower()
    media_type = "audio" if suffix in AUDIO_SUFFIXES else "video"
    file_name = f"remote-media{suffix or ('.m4a' if media_type == 'audio' else '.mp4')}"
    media = download_media_asset(url, blob_dir, file_name, url)
    raw_path = blob_dir / "raw.md"
    title = Path(parsed.path).stem or parsed.netloc or "remote-media"
    raw_lines = [
        f"Title: {title}",
        "Platform: web-video",
        f"Source URL: {url}",
        f"Stored media: {media.get('path') or ''}",
        f"Media type: {media_type}",
        f"Download status: {media.get('status') or ''}",
        f"File size bytes: {media.get('bytes') or ''}",
    ]
    if media.get("error"):
        raw_lines.append(f"Download error: {media.get('error')}")
    raw_text = "\n".join(raw_lines).strip() + "\n"
    raw_path.write_text(raw_text, encoding="utf-8")
    evidence = {
        "final_url": url,
        "canonical_url": canonicalize_url(url),
        "platform": "web-video",
        "title": title,
        "author": "",
        "content_type": media_type,
        "content_hash": sha256_text(raw_text, 16),
        "status": "200" if media.get("status") == "saved" else "",
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(blob_dir / str(media.get("path")), library) if media.get("path") else "",
        "raw_text_path": relpath(raw_path, library),
        "asset_count": 1 if media.get("status") == "saved" else 0,
        "assets": [media],
        "yt_dlp_path": "",
        "yt_dlp_available": False,
        "text_chars": len(raw_text),
        "source_key": f"remote-media:{sha256_text(canonicalize_url(url), 12)}",
        "evidence_quality": "remote_media_file" if media.get("status") == "saved" else "remote_media_failed",
        "capture_completeness": "remote_media_metadata" if media.get("status") == "saved" else "remote_media_download_failed",
    }
    if media.get("status") != "saved" or not media.get("path"):
        write_json(blob_dir / "remote-media-error.json", media)
        return evidence
    media_path = blob_dir / str(media["path"])
    if media_transcription_ready(library):
        transcript = transcribe_with_faster_whisper(library, media_path, blob_dir)
        transcript["path"] = relpath(media_path, library)
        evidence = merge_transcript_into_evidence(library, evidence, {**transcript, "transcript_status": transcript.get("status")})
    if media_type == "video":
        frames = extract_keyframes_from_video(library, blob_dir, media_path, "remote")
        evidence = enrich_visual_evidence(library, blob_dir, evidence, frames)
    return evidence


def capture_bilibili_public_evidence(library: Path, blob_dir: Path, url: str, max_assets: int) -> dict[str, Any] | None:
    bvid = extract_bvid(url)
    if not bvid:
        return None
    public_url = f"https://www.bilibili.com/video/{bvid}"
    view_url = f"https://api.bilibili.com/x/web-interface/view?bvid={urllib.parse.quote(bvid)}"
    view = fetch_json(view_url, referer=public_url)
    view_path = blob_dir / "bilibili-view.json"
    write_json(view_path, view)
    if view.get("_fetch_error") or view.get("code") not in {0, "0"}:
        return None

    data = view.get("data") or {}
    pages = data.get("pages") or []
    cid = str((pages[0] or {}).get("cid") or data.get("cid") or "") if pages else str(data.get("cid") or "")
    player: dict[str, Any] = {}
    conclusion: dict[str, Any] = {}
    player_path = ""
    conclusion_path = ""
    if cid:
        player_url = f"https://api.bilibili.com/x/player/v2?bvid={urllib.parse.quote(bvid)}&cid={urllib.parse.quote(cid)}"
        player = fetch_json(player_url, referer=public_url)
        player_file = blob_dir / "bilibili-player.json"
        write_json(player_file, player)
        player_path = relpath(player_file, library)
        conclusion_url = f"https://api.bilibili.com/x/web-interface/view/conclusion/get?bvid={urllib.parse.quote(bvid)}&cid={urllib.parse.quote(cid)}"
        conclusion = fetch_json(conclusion_url, referer=public_url)
        conclusion_file = blob_dir / "bilibili-conclusion.json"
        write_json(conclusion_file, conclusion)
        conclusion_path = relpath(conclusion_file, library)

    owner = data.get("owner") or {}
    stat = data.get("stat") or {}
    player_data = player.get("data") or {}
    subtitle_data = player_data.get("subtitle") or {}
    subtitles = subtitle_data.get("subtitles") or []
    need_login_subtitle = bool(player_data.get("need_login_subtitle") or subtitle_data.get("need_login_subtitle"))
    if subtitles:
        subtitle_state = f"{len(subtitles)} subtitle track(s) listed"
    elif need_login_subtitle:
        subtitle_state = "needs_login_or_no_public_subtitle"
    else:
        subtitle_state = "no_public_subtitle_listed"

    image_urls = []
    for key in ["pic", "first_frame"]:
        value = data.get(key)
        if isinstance(value, str) and value and value not in image_urls:
            image_urls.append(value)
    image_assets = download_assets(image_urls, blob_dir / "assets", public_url, max_assets)

    desc = str(data.get("desc") or "").strip()
    title = str(data.get("title") or bvid).strip()
    author = str(owner.get("name") or "").strip()
    raw_lines = [
        f"Title: {title}",
        "Platform: Bilibili",
        f"BVID: {bvid}",
        f"AV ID: {data.get('aid') or ''}",
        f"CID: {cid}",
        f"Author: {author}",
        f"Published at: {format_timestamp(data.get('pubdate'))}",
        f"Duration seconds: {data.get('duration') or ''}",
        f"Subtitle state: {subtitle_state}",
        f"View count: {stat.get('view') or ''}",
        f"Danmaku count: {stat.get('danmaku') or ''}",
        f"Like count: {stat.get('like') or ''}",
        f"Coin count: {stat.get('coin') or ''}",
        f"Favorite count: {stat.get('favorite') or ''}",
        f"Share count: {stat.get('share') or ''}",
        "",
        "Description:",
        desc or "pending",
    ]
    if subtitles:
        raw_lines.extend(["", "Subtitle tracks:"])
        for subtitle in subtitles:
            raw_lines.append(f"- {subtitle.get('lan_doc') or subtitle.get('lan')}: {subtitle.get('subtitle_url') or ''}")
    raw_path = blob_dir / "raw.md"
    clean_text = "\n".join(raw_lines).strip()
    raw_path.write_text(clean_text, encoding="utf-8")
    content_hash = sha256_text(clean_text, 16)
    return {
        "final_url": public_url,
        "canonical_url": canonicalize_url(public_url),
        "platform": "bilibili",
        "title": title,
        "author": author,
        "content_type": "video",
        "content_hash": content_hash,
        "status": str(view.get("_http_status") or "200"),
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(view_path, library),
        "raw_text_path": relpath(raw_path, library),
        "asset_count": len(image_assets),
        "assets": image_assets,
        "yt_dlp_path": "",
        "yt_dlp_available": False,
        "text_chars": len(clean_text),
        "source_key": f"bilibili:{bvid}",
        "evidence_quality": "bilibili_public_api_metadata",
        "capture_completeness": "metadata_description_cover_first_frame",
        "subtitle_state": subtitle_state,
        "platform_evidence": {
            "bvid": bvid,
            "cid": cid,
            "view_api_path": relpath(view_path, library),
            "player_api_path": player_path,
            "conclusion_api_path": conclusion_path,
            "subtitle_count": len(subtitles),
            "need_login_subtitle": need_login_subtitle,
        },
    }


def capture_youtube_platform_transcript(library: Path, blob_dir: Path, video_id: str) -> dict[str, Any]:
    python = python_with_module("youtube_transcript_api", library)
    if not python:
        return {"status": "skipped", "error": "youtube_transcript_api not available"}
    transcript_json = blob_dir / "youtube-transcript.json"
    transcript_md = blob_dir / "youtube-transcript.md"
    error_json = blob_dir / "youtube-transcript-error.json"
    code = r'''
import json
import sys
from pathlib import Path
from youtube_transcript_api import YouTubeTranscriptApi

video_id, json_path, text_path, error_path = sys.argv[1:5]
languages = ["zh-Hans", "zh-Hant", "zh-CN", "zh-TW", "zh", "en", "en-US"]
api = YouTubeTranscriptApi()

def as_dict(item):
    if isinstance(item, dict):
        return item
    if hasattr(item, "_asdict"):
        return item._asdict()
    return {
        "text": getattr(item, "text", ""),
        "start": getattr(item, "start", 0),
        "duration": getattr(item, "duration", 0),
    }

try:
    fetched = api.fetch(video_id, languages=languages, preserve_formatting=True)
    raw_items = fetched.to_raw_data() if hasattr(fetched, "to_raw_data") else [as_dict(item) for item in fetched]
    lines = []
    for item in raw_items:
        start = float(item.get("start", 0) or 0)
        duration = float(item.get("duration", 0) or 0)
        text = str(item.get("text", "")).replace("\n", " ").strip()
        if text:
            lines.append(f"[{start:.2f}-{start + duration:.2f}] {text}")
    payload = {
        "video_id": video_id,
        "language": getattr(fetched, "language", ""),
        "language_code": getattr(fetched, "language_code", ""),
        "is_generated": getattr(fetched, "is_generated", None),
        "segments": raw_items,
    }
    Path(json_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    Path(text_path).write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
except Exception as exc:
    Path(error_path).write_text(json.dumps({"video_id": video_id, "error": str(exc)}, ensure_ascii=False, indent=2), encoding="utf-8")
    raise SystemExit(2)
'''
    try:
        result = subprocess.run(
            [python, "-c", code, video_id, str(transcript_json), str(transcript_md), str(error_json)],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except Exception as exc:  # noqa: BLE001
        write_json(error_json, {"video_id": video_id, "error": str(exc)})
        return {"status": "failed", "error": str(exc)}
    if result.returncode != 0 or not transcript_md.exists():
        error = ""
        if error_json.exists():
            try:
                error = json.loads(error_json.read_text(encoding="utf-8")).get("error", "")
            except json.JSONDecodeError:
                error = error_json.read_text(encoding="utf-8", errors="replace")
        return {"status": "failed", "error": error or (result.stderr or result.stdout or "transcript fetch failed")[-1200:]}
    try:
        processed = postprocess_transcript_files(library, transcript_json)
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "failed", "error": f"invalid YouTube transcript JSON: {exc}"}
    return {**processed, "transcript_status": "saved"}


def capture_youtube_evidence(
    library: Path,
    blob_dir: Path,
    url: str,
    ytdlp_metadata: dict[str, Any] | None,
    ytdlp_path: Path,
    max_assets: int,
) -> dict[str, Any] | None:
    video_id = extract_youtube_video_id(url)
    if not video_id:
        return None
    public_url = f"https://www.youtube.com/watch?v={video_id}"
    metadata = ytdlp_metadata or {}
    if not metadata.get("title"):
        public_metadata = fetch_json("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(public_url, safe=""))
        if public_metadata.get("title"):
            metadata = {**metadata, "title": public_metadata["title"], "uploader": public_metadata.get("author_name", ""), "thumbnail": public_metadata.get("thumbnail_url", "")}
    title = str(metadata.get("title") or video_id).strip()
    author = str(metadata.get("uploader") or metadata.get("channel") or "").strip()
    description = str(metadata.get("description") or "").strip()
    duration = metadata.get("duration") or ""
    upload_date = str(metadata.get("upload_date") or "").strip()

    image_urls: list[str] = []
    thumbnail = metadata.get("thumbnail")
    if isinstance(thumbnail, str) and thumbnail:
        image_urls.append(thumbnail)
    for item in metadata.get("thumbnails") or []:
        candidate = item.get("url") if isinstance(item, dict) else ""
        if candidate and candidate not in image_urls:
            image_urls.append(candidate)
    if not image_urls:
        image_urls.append(f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")
    if os.environ.get("CONTENT_INTAKE_LINK_CAPTURE") == "1":
        image_urls = image_urls[:1]
    image_assets = download_assets(image_urls, blob_dir / "assets", public_url, max_assets)

    transcript = capture_youtube_platform_transcript(library, blob_dir, video_id)
    transcript_text = ""
    subtitle_state = "youtube_transcript_unavailable"
    if transcript.get("transcript_status") == "saved" and transcript.get("transcript_text_path"):
        transcript_text = read_blob_text(library, str(transcript.get("transcript_text_path")))
        subtitle_state = "youtube_transcript_saved"

    raw_path = blob_dir / "raw.md"
    raw_lines = [
        f"Title: {title}",
        "Platform: YouTube",
        f"Video ID: {video_id}",
        f"Author: {author}",
        f"Published at: {upload_date}",
        f"Duration seconds: {duration}",
        f"Subtitle state: {subtitle_state}",
        "",
        "Description:",
        description or "pending",
    ]
    if transcript_text:
        raw_lines.extend(["", "YouTube Transcript:", transcript_text.strip()])
    raw_text = "\n".join(raw_lines).strip() + "\n"
    raw_path.write_text(raw_text, encoding="utf-8")
    evidence = {
        "final_url": public_url,
        "canonical_url": canonicalize_url(public_url),
        "platform": "youtube",
        "title": title,
        "author": author,
        "description": description,
        "published_at": f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}" if re.fullmatch(r"\d{8}", upload_date) else "",
        "capture_method": "youtube_platform_transcript" if transcript_text else "youtube_metadata",
        "content_type": "video",
        "content_hash": sha256_text(raw_text, 16),
        "status": "200" if ytdlp_metadata else "",
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(ytdlp_path, library) if ytdlp_metadata else "",
        "raw_text_path": relpath(raw_path, library),
        "asset_count": len(image_assets),
        "assets": image_assets,
        "yt_dlp_path": relpath(ytdlp_path, library) if ytdlp_metadata else "",
        "yt_dlp_available": bool(ytdlp_metadata),
        "yt_dlp_auth_mode": yt_dlp_auth_summary(library).get("mode", "") if ytdlp_metadata else "",
        "text_chars": len(raw_text),
        "source_key": f"youtube:{video_id}",
        "evidence_quality": ("youtube_ytdlp_metadata" if ytdlp_metadata else "youtube_public_metadata") + ("_transcript_api" if transcript_text else ""),
        "capture_completeness": "metadata_description_thumbnail" + ("_youtube_transcript" if transcript_text else ""),
        "subtitle_state": subtitle_state,
        "transcript_status": transcript.get("transcript_status") or transcript.get("status") or "skipped",
        "transcript_text_path": transcript.get("transcript_text_path", ""),
        "transcript_original_path": transcript.get("transcript_original_path", ""),
        "transcript_json_path": transcript.get("transcript_json_path", ""),
        "transcript_chars": transcript.get("transcript_chars", 0),
        "transcript_language": transcript.get("transcript_language", ""),
        "transcript_text_variant": transcript.get("transcript_text_variant", ""),
        "translation_status": transcript.get("translation_status", ""),
        "platform_evidence": {
            "video_id": video_id,
            "transcript_error": transcript.get("error", ""),
        },
    }
    if os.environ.get("CONTENT_INTAKE_LINK_CAPTURE") == "1":
        # Link saving preserves source text/subtitles without running an unsolicited
        # video-analysis workflow or downloading a silent frame-analysis video.
        evidence["capture_completeness"] = "description_thumbnail" + ("_youtube_transcript" if transcript_text else "_no_transcript")
        return evidence
    if transcript_text:
        audio = download_audio_for_transcript(library, blob_dir, public_url)
        evidence["audio_status"] = audio.get("status", "failed")
        if audio.get("status") == "saved":
            evidence["audio_path"] = audio.get("path", "")
            evidence["audio_bytes"] = audio.get("bytes", 0)
            evidence["capture_completeness"] += "_source_audio"
        else:
            evidence["audio_error"] = audio.get("error", "")
            write_json(blob_dir / "audio-evidence-error.json", {"stage": "download_source_audio", **audio})
    else:
        asr = maybe_capture_audio_transcript(library, blob_dir, url)
        evidence = merge_transcript_into_evidence(library, evidence, asr)
    frames = maybe_capture_visual_frames(library, blob_dir, public_url)
    evidence = enrich_visual_evidence(library, blob_dir, evidence, frames)
    return evidence


def capture_ytdlp_video_evidence(
    library: Path,
    blob_dir: Path,
    url: str,
    platform: str,
    ytdlp_metadata: dict[str, Any] | None,
    ytdlp_path: Path,
    max_assets: int,
) -> dict[str, Any] | None:
    if not ytdlp_metadata:
        return None
    if ytdlp_metadata.get("_type") == "playlist":
        entries = ytdlp_metadata.get("entries") or []
        if entries:
            return None
    title = str(ytdlp_metadata.get("title") or ytdlp_metadata.get("fulltitle") or ytdlp_metadata.get("id") or "video").strip()
    author = str(
        ytdlp_metadata.get("uploader")
        or ytdlp_metadata.get("channel")
        or ytdlp_metadata.get("creator")
        or ytdlp_metadata.get("artist")
        or ""
    ).strip()
    description = str(ytdlp_metadata.get("description") or "").strip()
    webpage_url = str(ytdlp_metadata.get("webpage_url") or ytdlp_metadata.get("original_url") or url).strip()
    source_id = str(ytdlp_metadata.get("id") or ytdlp_metadata.get("display_id") or "").strip()
    extractor = str(ytdlp_metadata.get("extractor_key") or ytdlp_metadata.get("extractor") or platform).strip()
    duration = ytdlp_metadata.get("duration") or ytdlp_metadata.get("duration_string") or ""
    upload_date = str(ytdlp_metadata.get("upload_date") or ytdlp_metadata.get("release_date") or "").strip()
    view_count = ytdlp_metadata.get("view_count")
    like_count = ytdlp_metadata.get("like_count")
    comment_count = ytdlp_metadata.get("comment_count")

    image_urls: list[str] = []
    for key in ["thumbnail", "display_id"]:
        value = ytdlp_metadata.get(key)
        if key == "thumbnail" and isinstance(value, str) and value and value not in image_urls:
            image_urls.append(value)
    for item in ytdlp_metadata.get("thumbnails") or []:
        candidate = item.get("url") if isinstance(item, dict) else ""
        if candidate and candidate not in image_urls:
            image_urls.append(str(candidate))
    image_assets = download_assets(image_urls, blob_dir / "assets", webpage_url or url, max_assets)

    subtitles = ytdlp_metadata.get("subtitles") or {}
    auto_captions = ytdlp_metadata.get("automatic_captions") or {}
    if subtitles:
        subtitle_state = f"{len(subtitles)} subtitle language(s) listed"
    elif auto_captions:
        subtitle_state = f"{len(auto_captions)} automatic caption language(s) listed"
    else:
        subtitle_state = "no_public_subtitle_listed"

    raw_path = blob_dir / "raw.md"
    raw_lines = [
        f"Title: {title}",
        f"Platform: {platform}",
        f"Extractor: {extractor}",
        f"Source ID: {source_id}",
        f"Author: {author}",
        f"Published at: {upload_date}",
        f"Duration seconds: {duration}",
        f"Subtitle state: {subtitle_state}",
        f"View count: {view_count if view_count is not None else ''}",
        f"Like count: {like_count if like_count is not None else ''}",
        f"Comment count: {comment_count if comment_count is not None else ''}",
        f"Webpage URL: {webpage_url}",
        "",
        "Description:",
        description or "pending",
    ]
    tags = [str(value) for value in (ytdlp_metadata.get("tags") or []) if value]
    categories = [str(value) for value in (ytdlp_metadata.get("categories") or []) if value]
    if tags:
        raw_lines.extend(["", "Tags:", ", ".join(tags[:40])])
    if categories:
        raw_lines.extend(["", "Categories:", ", ".join(categories[:20])])
    raw_text = "\n".join(raw_lines).strip() + "\n"
    raw_path.write_text(raw_text, encoding="utf-8")

    evidence = {
        "final_url": webpage_url or url,
        "canonical_url": canonicalize_url(webpage_url or url),
        "platform": platform,
        "title": title,
        "author": author,
        "content_type": "video",
        "content_hash": sha256_text(raw_text, 16),
        "status": "200",
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(ytdlp_path, library),
        "raw_text_path": relpath(raw_path, library),
        "asset_count": len(image_assets),
        "assets": image_assets,
        "yt_dlp_path": relpath(ytdlp_path, library),
        "yt_dlp_available": True,
        "yt_dlp_auth_mode": yt_dlp_auth_summary(library).get("mode", ""),
        "text_chars": len(raw_text),
        "source_key": f"{platform}:{source_id}" if source_id else source_key_for_url(webpage_url or url),
        "evidence_quality": "generic_ytdlp_metadata",
        "capture_completeness": "metadata_description_thumbnail_ytdlp_metadata",
        "subtitle_state": subtitle_state,
        "platform_evidence": {
            "extractor": extractor,
            "source_id": source_id,
            "webpage_url": webpage_url,
            "subtitle_languages": sorted(subtitles.keys()) if isinstance(subtitles, dict) else [],
            "automatic_caption_languages": sorted(auto_captions.keys()) if isinstance(auto_captions, dict) else [],
        },
    }
    transcript = maybe_capture_audio_transcript(library, blob_dir, webpage_url or url)
    evidence = merge_transcript_into_evidence(library, evidence, transcript)
    frames = maybe_capture_visual_frames(library, blob_dir, webpage_url or url)
    evidence = enrich_visual_evidence(library, blob_dir, evidence, frames)
    return evidence


def media_transcription_ready(library: Path) -> bool:
    capabilities = load_capabilities(library)
    media = ((capabilities.get("platforms") or {}).get("media-transcription") or {})
    if media.get("state") == "ready":
        return True
    return bool(python_with_module("faster_whisper", library) and find_executable("ffmpeg", library_tool_dirs(library)))


def download_audio_for_transcript(library: Path, blob_dir: Path, url: str) -> dict[str, Any]:
    executable = find_executable("yt-dlp", library_tool_dirs(library))
    if not executable:
        return {"status": "skipped", "error": "yt-dlp not available"}
    output_template = blob_dir / "transcript-audio.%(ext)s"
    try:
        result = subprocess.run(
            [
                executable,
                "--no-playlist",
                "-x",
                "--audio-format",
                "m4a",
                "--audio-quality",
                "5",
                *yt_dlp_auth_args(library),
                "-o",
                str(output_template),
                url,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=360,
        )
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": str(exc)}
    audio_files = sorted(blob_dir.glob("transcript-audio.*"))
    if result.returncode != 0 or not audio_files:
        return {
            "status": "failed",
            "error": (result.stderr or result.stdout or "yt-dlp did not produce audio").strip()[-1200:],
        }
    audio_path = audio_files[-1]
    return {"status": "saved", "path": relpath(audio_path, library), "bytes": audio_path.stat().st_size}


def is_chinese_language(language: str) -> bool:
    normalized = language.lower().replace("_", "-")
    return normalized == "zh" or normalized.startswith("zh-") or normalized in {"yue", "cmn"}


def is_english_language(language: str) -> bool:
    normalized = language.lower().replace("_", "-")
    return normalized == "en" or normalized.startswith("en-")


def prepare_transcript_segments(
    language: str,
    segments: list[dict[str, Any]],
    *,
    simplify: Any = None,
    simplified_texts: list[str] | None = None,
    translations: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    processed: list[dict[str, Any]] = []
    if is_chinese_language(language):
        valid_simplified = simplified_texts if simplified_texts and len(simplified_texts) == len(segments) else None
        for index, segment in enumerate(segments):
            item = dict(segment)
            original = str(item.get("text") or "").strip()
            simplified = str(valid_simplified[index] if valid_simplified else (simplify(original) if simplify else original)).strip()
            item["text"] = simplified
            if simplified != original:
                item["original_text"] = original
            processed.append(item)
        return processed, "simplified_chinese" if valid_simplified or simplify else "simplification_pending"

    if is_english_language(language):
        valid_translations = translations if translations and len(translations) == len(segments) else None
        for index, segment in enumerate(segments):
            item = dict(segment)
            item["text"] = str(item.get("text") or "").strip()
            if valid_translations:
                item["translation_zh_hans"] = str(valid_translations[index]).strip()
            processed.append(item)
        return processed, "bilingual_en_zh_hans" if valid_translations else "translation_pending"

    return [dict(segment) for segment in segments], "original_language"


def render_original_transcript_markdown(segments: list[dict[str, Any]]) -> str:
    lines = [
        f"[{float(item.get('start') or 0):.2f}-{transcript_segment_end(item):.2f}] {str(item.get('text') or '').strip()}"
        for item in segments
        if str(item.get("text") or "").strip()
    ]
    return "\n".join(lines).strip() + "\n"


def transcript_segment_end(item: dict[str, Any]) -> float:
    start = float(item.get("start") or 0)
    if item.get("end") is not None:
        return float(item.get("end") or 0)
    return start + float(item.get("duration") or 0)


def render_transcript_markdown(language: str, segments: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in segments:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        timestamp = f"[{float(item.get('start') or 0):.2f}-{transcript_segment_end(item):.2f}]"
        if is_english_language(language):
            lines.append(f"{timestamp} English: {text}")
            lines.append(f"{timestamp} 简体中文：{str(item.get('translation_zh_hans') or 'pending').strip()}")
        else:
            lines.append(f"{timestamp} {text}")
    return "\n".join(lines).strip() + "\n"


def simplify_chinese_text(text: str, library: Path) -> str:
    python = python_with_module("opencc", library)
    if not python:
        return text
    code = "from opencc import OpenCC; import sys; print(OpenCC('t2s').convert(sys.stdin.read()), end='')"
    try:
        result = subprocess.run(
            [python, "-c", code],
            input=text,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001
        return text
    return result.stdout if result.returncode == 0 else text


def simplify_chinese_segments(segments: list[dict[str, Any]], library: Path) -> list[str] | None:
    python = python_with_module("opencc", library)
    if not python:
        return None
    texts = [str(item.get("text") or "").strip() for item in segments]
    code = (
        "from opencc import OpenCC; import json,sys; "
        "c=OpenCC('t2s'); print(json.dumps([c.convert(x) for x in json.load(sys.stdin)], ensure_ascii=False))"
    )
    try:
        result = subprocess.run(
            [python, "-c", code],
            input=json.dumps(texts, ensure_ascii=False),
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        converted = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        return None
    if not isinstance(converted, list) or len(converted) != len(texts):
        return None
    return [str(value) for value in converted]


def translate_english_segments(segments: list[dict[str, Any]]) -> list[str] | None:
    executable = translation_command_executable()
    if not executable:
        return None
    payload = {
        "source_language": "en",
        "target_language": "zh-Hans",
        "segments": [str(item.get("text") or "").strip() for item in segments],
    }
    try:
        result = subprocess.run(
            [executable],
            input=json.dumps(payload, ensure_ascii=False),
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )
        output = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        return None
    translations = output.get("translations") if isinstance(output, dict) else output
    if not isinstance(translations, list) or len(translations) != len(segments):
        return None
    return [str(value) for value in translations]


def translation_command_executable() -> str:
    """Return an executable-only local translator command.

    Credentials and flags must be supplied through the translator's own
    environment or configuration so they never enter this process' argv or
    the public capabilities snapshot.
    """
    raw = os.environ.get("CONTENT_INTAKE_TRANSLATE_COMMAND", "").strip()
    if not raw:
        return ""
    expanded = Path(raw).expanduser()
    if expanded.exists() and expanded.is_file():
        return str(expanded)
    try:
        parts = shlex.split(raw)
    except ValueError:
        return ""
    return parts[0] if len(parts) == 1 else ""


def translate_english_segments_with_model(library: Path, segments: list[dict[str, Any]]) -> dict[str, Any]:
    config = load_model_config(library)
    profile_name = str((config.get("routes") or {}).get("translation") or "")
    profile = (config.get("profiles") or {}).get(profile_name) or {}
    if not profile_name or str(profile.get("runtime") or "") != "openai-compatible":
        return {"status": "unavailable", "error_code": "translation_route_not_remote"}
    if "translation" not in set(profile.get("capabilities") or []) and "text" not in set(profile.get("capabilities") or []):
        return {"status": "unavailable", "error_code": "translation_capability_missing", "profile": profile_name}
    if not config.get("remote_content_allowed"):
        return {"status": "unavailable", "error_code": "remote_content_not_allowed", "profile": profile_name}
    api_key = resolve_model_api_key(library, profile)
    if not api_key:
        return {"status": "unavailable", "error_code": "credential_missing", "profile": profile_name}
    evidence = [
        {
            "evidence_id": f"translation-segment-{index}",
            "source_index": index,
            "text": str(segment.get("text") or "").strip(),
        }
        for index, segment in enumerate(segments)
    ]
    chunks = chunk_analysis_request(
        {
            "role": "translation",
            "source_language": "en",
            "target_language": "zh-Hans",
            "evidence": evidence,
            "output_contract": {"translations": ["Simplified Chinese string in the same order as evidence"]},
        },
        max_chars=int(profile.get("max_input_chars") or 60000),
    )
    translated: list[str | None] = [None] * len(segments)
    model_results: list[dict[str, Any]] = []
    for chunk in chunks:
        result = call_openai_compatible(
            profile,
            api_key,
            [
                {
                    "role": "system",
                    "content": "Translate every English segment into faithful Simplified Chinese. Preserve order and return one JSON object only.",
                },
                {"role": "user", "content": json.dumps(chunk, ensure_ascii=False)},
            ],
        )
        model_results.append(result)
        if result.get("status") != "completed":
            return {
                "status": "failed",
                "error_code": result.get("error_code") or "translation_model_failed",
                "profile": profile_name,
                "chunk_count": len(chunks),
            }
        values = (result.get("output") or {}).get("translations")
        chunk_evidence = chunk.get("evidence") or []
        if not isinstance(values, list) or len(values) != len(chunk_evidence):
            return {"status": "failed", "error_code": "translation_alignment_invalid", "profile": profile_name, "chunk_count": len(chunks)}
        for entry, value in zip(chunk_evidence, values):
            index = int(entry.get("source_index"))
            translated[index] = str(value).strip()
    if any(value is None for value in translated):
        return {"status": "failed", "error_code": "translation_alignment_incomplete", "profile": profile_name, "chunk_count": len(chunks)}
    return {
        "status": "saved",
        "translations": [str(value) for value in translated],
        "profile": profile_name,
        "model": str((model_results[-1].get("model") if model_results else "") or profile.get("model") or ""),
        "usage": merge_model_usage(model_results),
        "latency_ms": sum(int(result.get("latency_ms") or 0) for result in model_results),
        "chunk_count": len(chunks),
    }


def postprocess_transcript_files(library: Path, transcript_json: Path) -> dict[str, Any]:
    transcript_data = json.loads(transcript_json.read_text(encoding="utf-8"))
    language = str(transcript_data.get("language_code") or transcript_data.get("language") or "").lower()
    stored_segments = list(transcript_data.get("segments") or [])
    raw_segments = []
    for segment in stored_segments:
        item = dict(segment)
        item["text"] = str(item.get("original_text") or item.get("text") or "").strip()
        item.pop("original_text", None)
        item.pop("translation_zh_hans", None)
        raw_segments.append(item)

    transcript_md = transcript_json.with_suffix(".md")
    transcript_original_md = transcript_json.with_name(f"{transcript_json.stem}-original.md")
    transcript_original_md.write_text(render_original_transcript_markdown(raw_segments), encoding="utf-8")
    simplified_texts = simplify_chinese_segments(raw_segments, library) if is_chinese_language(language) else None
    translation_model: dict[str, Any] = {}
    translations = None
    if is_english_language(language):
        translation_route = str(((load_model_config(library).get("routes") or {}).get("translation") or "")).strip()
        try:
            translation_model = translate_english_segments_with_model(library, raw_segments)
        except Exception as exc:  # noqa: BLE001 - translation must never invalidate captured evidence.
            translation_model = {"status": "failed", "error_code": "translation_model_failed", "error": str(exc)}
        if translation_model.get("status") == "saved":
            translations = list(translation_model.get("translations") or [])
        elif not translation_route:
            translations = translate_english_segments(raw_segments)
    processed_segments, language_status = prepare_transcript_segments(
        language,
        raw_segments,
        simplified_texts=simplified_texts,
        translations=translations,
    )
    transcript_md.write_text(render_transcript_markdown(language, processed_segments), encoding="utf-8")
    transcript_data["segments"] = processed_segments
    transcript_data["text_variant"] = language_status
    transcript_data["translation_status"] = (
        "saved" if language_status == "bilingual_en_zh_hans" else
        "pending" if language_status == "translation_pending" else
        "not_required"
    )
    if translation_model:
        transcript_data["translation_model"] = {
            key: value
            for key, value in translation_model.items()
            if key in {"status", "error_code", "profile", "model", "usage", "latency_ms", "chunk_count"}
        }
    transcript_data["original_text_path"] = relpath(transcript_original_md, library)
    write_json(transcript_json, transcript_data)
    text = transcript_md.read_text(encoding="utf-8")
    return {
        "status": "saved",
        "model": str(transcript_data.get("model") or ""),
        "transcript_language": language,
        "transcript_text_variant": language_status,
        "translation_status": transcript_data["translation_status"],
        "translation_model": transcript_data.get("translation_model") or {},
        "transcript_text_path": relpath(transcript_md, library),
        "transcript_original_path": relpath(transcript_original_md, library),
        "transcript_json_path": relpath(transcript_json, library),
        "transcript_chars": len(text),
    }


def transcribe_with_faster_whisper(library: Path, audio_path: Path, blob_dir: Path) -> dict[str, Any]:
    python = python_with_module("faster_whisper", library)
    if not python:
        return {"status": "skipped", "error": "faster_whisper not available"}
    model_name = os.environ.get("CONTENT_INTAKE_ASR_MODEL", "base")
    transcript_json = blob_dir / "transcript.json"
    transcript_md = blob_dir / "transcript.md"
    code = r'''
import json
import sys
from pathlib import Path
from faster_whisper import WhisperModel

audio_path, json_path, text_path, model_name = sys.argv[1:5]
model = WhisperModel(model_name, device="cpu", compute_type="int8")
segments, info = model.transcribe(audio_path, vad_filter=True)
items = []
for segment in segments:
    items.append({"start": segment.start, "end": segment.end, "text": segment.text.strip()})
lines = [f"[{item['start']:.2f}-{item['end']:.2f}] {item['text']}" for item in items if item["text"]]
Path(text_path).write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
Path(json_path).write_text(json.dumps({
    "language": getattr(info, "language", ""),
    "language_probability": getattr(info, "language_probability", None),
    "duration": getattr(info, "duration", None),
    "model": model_name,
    "segments": items,
}, ensure_ascii=False, indent=2), encoding="utf-8")
'''
    try:
        result = subprocess.run(
            [python, "-c", code, str(audio_path), str(transcript_json), str(transcript_md), model_name],
            check=False,
            capture_output=True,
            text=True,
            timeout=900,
        )
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": str(exc), "model": model_name}
    if result.returncode != 0:
        return {"status": "failed", "error": (result.stderr or result.stdout or "").strip()[-2000:], "model": model_name}
    try:
        return postprocess_transcript_files(library, transcript_json)
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "failed", "error": f"invalid ASR transcript JSON: {exc}", "model": model_name}


def maybe_capture_audio_transcript(library: Path, blob_dir: Path, url: str) -> dict[str, Any]:
    if not media_transcription_ready(library):
        return {"status": "skipped", "error": "media-transcription is not ready"}
    audio = download_audio_for_transcript(library, blob_dir, url)
    if audio.get("status") != "saved":
        write_json(blob_dir / "transcript-error.json", {"stage": "download_audio", **audio})
        return audio
    audio_path = library / str(audio.get("path"))
    transcript = transcribe_with_faster_whisper(library, audio_path, blob_dir)
    if transcript.get("status") != "saved":
        write_json(blob_dir / "transcript-error.json", {"stage": "transcribe", **transcript})
        return {**audio, "transcript_status": transcript.get("status"), "transcript_error": transcript.get("error", "")}
    return {**audio, **transcript, "transcript_status": "saved"}


def visual_frames_ready(library: Path) -> bool:
    capabilities = load_capabilities(library)
    visual = ((capabilities.get("platforms") or {}).get("visual-frames") or {})
    if visual.get("state") == "ready":
        return True
    return bool(find_executable("ffmpeg", library_tool_dirs(library)))


def probe_media_duration(library: Path, video_path: Path) -> float:
    executable = find_executable("ffprobe", library_tool_dirs(library))
    if not executable:
        return 0.0
    try:
        result = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return max(0.0, float((result.stdout or "0").strip())) if result.returncode == 0 else 0.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def probe_last_video_frame_timestamp(library: Path, video_path: Path, duration: float) -> float:
    executable = find_executable("ffprobe", library_tool_dirs(library))
    if not executable or duration <= 0:
        return max(0.0, duration)
    try:
        result = subprocess.run(
            [
                executable,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=avg_frame_rate",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        rate_text = (result.stdout or "").strip().splitlines()[0]
        numerator, denominator = rate_text.split("/", 1)
        frame_rate = float(numerator) / float(denominator)
        return max(0.0, duration - (1.0 / frame_rate)) if result.returncode == 0 and frame_rate > 0 else duration
    except (IndexError, OSError, ValueError, ZeroDivisionError, subprocess.SubprocessError):
        return duration


def extract_keyframes_from_video(
    library: Path,
    blob_dir: Path,
    video_path: Path,
    label: str = "visual",
    max_frames: int = 240,
) -> dict[str, Any]:
    if not visual_frames_ready(library):
        return {"visual_frame_status": "skipped", "error": "visual-frames is not ready"}
    executable = find_executable("ffmpeg", library_tool_dirs(library))
    if not executable:
        return {"visual_frame_status": "skipped", "error": "ffmpeg not available"}
    if not video_path.exists():
        return {"visual_frame_status": "failed", "error": f"video file not found: {video_path}"}
    frame_dir = blob_dir / "frames"
    frame_dir.mkdir(parents=True, exist_ok=True)
    for pattern in (f"{label}-periodic-*.jpg", f"{label}-scene-*.jpg", f"{label}-end.jpg"):
        for stale_path in frame_dir.glob(pattern):
            stale_path.unlink(missing_ok=True)
    duration = probe_media_duration(library, video_path)
    end_timestamp = probe_last_video_frame_timestamp(library, video_path, duration)
    interval = frame_sample_interval(duration)
    periodic_pattern = frame_dir / f"{label}-periodic-%04d.jpg"
    try:
        result = subprocess.run(
            [
                executable,
                "-y",
                "-i",
                str(video_path),
                "-vf",
                f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{interval:g})',showinfo,scale=960:-2:force_original_aspect_ratio=decrease",
                "-fps_mode",
                "vfr",
                "-q:v",
                "3",
                str(periodic_pattern),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=1800,
        )
    except Exception as exc:  # noqa: BLE001
        return {"visual_frame_status": "failed", "error": str(exc)}
    periodic_frames = sorted(frame_dir.glob(f"{label}-periodic-*.jpg"))
    if result.returncode != 0 or not periodic_frames:
        return {
            "visual_frame_status": "failed",
            "error": (result.stderr or result.stdout or "ffmpeg did not produce frames").strip()[-1600:],
        }
    records: list[dict[str, Any]] = []
    periodic_times = [float(value) for value in re.findall(r"pts_time:([0-9.]+)", result.stderr or "")]
    for index, path in enumerate(periodic_frames):
        timestamp = periodic_times[index] if index < len(periodic_times) else min(duration, index * interval)
        records.append({"path": relpath(path, library), "timestamp": round(timestamp, 3), "kind": "periodic"})

    if duration > 0 and records[-1]["timestamp"] < end_timestamp - 1.0:
        last_path = frame_dir / f"{label}-end.jpg"
        try:
            last_result = subprocess.run(
                [
                    executable,
                    "-y",
                    "-ss",
                    f"{max(0.0, end_timestamp - 0.05):.3f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=960:-2:force_original_aspect_ratio=decrease",
                    "-q:v",
                    "3",
                    str(last_path),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if last_result.returncode == 0 and last_path.exists():
                records.append({"path": relpath(last_path, library), "timestamp": round(end_timestamp, 3), "kind": "end"})
        except Exception:
            pass

    scene_pattern = frame_dir / f"{label}-scene-%04d.jpg"
    try:
        scene_result = subprocess.run(
            [
                executable,
                "-y",
                "-i",
                str(video_path),
                "-vf",
                "select='gt(scene,0.35)',showinfo,scale=960:-2:force_original_aspect_ratio=decrease",
                "-fps_mode",
                "vfr",
                "-frames:v",
                str(max_frames),
                "-q:v",
                "3",
                str(scene_pattern),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=1800,
        )
        scene_frames = sorted(frame_dir.glob(f"{label}-scene-*.jpg")) if scene_result.returncode == 0 else []
        scene_times = [float(value) for value in re.findall(r"pts_time:([0-9.]+)", scene_result.stderr or "")]
        existing_times = [float(record["timestamp"]) for record in records]
        for index, path in enumerate(scene_frames):
            timestamp = scene_times[index] if index < len(scene_times) else 0.0
            if any(abs(timestamp - current) <= 0.75 for current in existing_times):
                continue
            records.append({"path": relpath(path, library), "timestamp": round(timestamp, 3), "kind": "scene"})
            existing_times.append(timestamp)
    except Exception:
        pass

    records.sort(key=lambda item: (float(item["timestamp"]), str(item["path"])))
    timestamps = [float(item["timestamp"]) for item in records]
    coverage = visual_coverage_metrics(duration, timestamps)
    manifest_path = blob_dir / "frame-manifest.json"
    write_json(manifest_path, {"schema_version": 1, "duration": duration, "interval": interval, "coverage": coverage, "frames": records})
    return {
        "visual_frame_status": "saved",
        "visual_frame_dir": relpath(frame_dir, library),
        "visual_frame_paths": [str(item["path"]) for item in records],
        "visual_frame_timestamps": timestamps,
        "visual_frame_timestamp_map": {str(item["path"]): float(item["timestamp"]) for item in records},
        "visual_frame_count": len(records),
        "visual_source_video_path": relpath(video_path, library),
        "visual_frame_manifest_path": relpath(manifest_path, library),
        "media_duration": duration,
        "visual_coverage_status": coverage["status"],
        "visual_coverage_max_gap": coverage["max_gap"],
        "visual_coverage_required_gap": coverage["required_max_gap"],
    }


def download_video_for_frames(library: Path, blob_dir: Path, url: str) -> dict[str, Any]:
    executable = find_executable("yt-dlp", library_tool_dirs(library))
    if not executable:
        return {"status": "skipped", "error": "yt-dlp not available"}
    output_template = blob_dir / "visual-video.%(ext)s"
    try:
        result = subprocess.run(
            [
                executable,
                "--no-playlist",
                "--max-filesize",
                "220M",
                "-f",
                "bestvideo[height<=480][ext=mp4]/best[height<=480][ext=mp4]/bestvideo[height<=480]/worstvideo/worst",
                *yt_dlp_auth_args(library),
                "-o",
                str(output_template),
                url,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=420,
        )
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": str(exc)}
    video_files = sorted(
        path
        for path in blob_dir.glob("visual-video.*")
        if path.suffix.lower() in {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
    )
    if result.returncode != 0 or not video_files:
        return {
            "status": "failed",
            "error": (result.stderr or result.stdout or "yt-dlp did not produce a visual video").strip()[-1600:],
        }
    video_path = video_files[-1]
    return {"status": "saved", "path": relpath(video_path, library), "bytes": video_path.stat().st_size}


def maybe_capture_visual_frames(library: Path, blob_dir: Path, url: str) -> dict[str, Any]:
    if not visual_frames_ready(library):
        return {"visual_frame_status": "skipped", "error": "visual-frames is not ready"}
    video = download_video_for_frames(library, blob_dir, url)
    if video.get("status") != "saved":
        write_json(blob_dir / "visual-frame-error.json", {"stage": "download_video", **video})
        return {"visual_frame_status": video.get("status", "failed"), "visual_frame_error": video.get("error", "")}
    video_path = library / str(video.get("path"))
    frames = extract_keyframes_from_video(library, blob_dir, video_path, "visual")
    if frames.get("visual_frame_status") != "saved":
        write_json(blob_dir / "visual-frame-error.json", {"stage": "extract_frames", **video, **frames})
        return {**frames, "visual_source_video_path": video.get("path", "")}
    return frames


def merge_visual_frames_into_evidence(evidence: dict[str, Any], frames: dict[str, Any]) -> dict[str, Any]:
    status = frames.get("visual_frame_status") or frames.get("status") or "skipped"
    evidence["visual_frame_status"] = status
    if frames.get("visual_frame_error") or frames.get("error"):
        evidence["visual_frame_error"] = frames.get("visual_frame_error") or frames.get("error")
    if status != "saved":
        return evidence
    evidence["visual_frame_dir"] = frames.get("visual_frame_dir", "")
    evidence["visual_frame_paths"] = frames.get("visual_frame_paths", [])
    evidence["visual_frame_timestamps"] = frames.get("visual_frame_timestamps", [])
    evidence["visual_frame_timestamp_map"] = frames.get("visual_frame_timestamp_map", {})
    evidence["visual_frame_count"] = frames.get("visual_frame_count", 0)
    evidence["visual_source_video_path"] = frames.get("visual_source_video_path", "")
    evidence["visual_frame_manifest_path"] = frames.get("visual_frame_manifest_path", "")
    evidence["media_duration"] = frames.get("media_duration", 0.0)
    evidence["visual_coverage_status"] = frames.get("visual_coverage_status", "incomplete")
    evidence["visual_coverage_max_gap"] = frames.get("visual_coverage_max_gap")
    evidence["visual_coverage_required_gap"] = frames.get("visual_coverage_required_gap")
    evidence["evidence_quality"] = (evidence.get("evidence_quality") or "source_evidence") + "_frames"
    completeness = evidence.get("capture_completeness") or ""
    if "visual_frames" not in completeness:
        evidence["capture_completeness"] = (completeness + "_visual_frames").strip("_")
    return evidence


def tesseract_executable(library: Path) -> str:
    extra_dirs = [*library_tool_dirs(library)]
    if os.name != "nt":
        extra_dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
    return find_executable("tesseract", extra_dirs)


def frame_ocr_ready(library: Path) -> bool:
    capabilities = load_capabilities(library)
    ocr = ((capabilities.get("platforms") or {}).get("ocr") or {})
    if ocr.get("state") == "ready":
        return True
    if ocr.get("state") == "disabled_by_user":
        return False
    return bool(python_with_module("rapidocr_onnxruntime", library) or tesseract_executable(library))


def resolve_saved_image_paths(library: Path, blob_dir: Path, assets: list[dict[str, Any]]) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for asset in assets:
        if asset.get("status") != "saved" or not asset.get("path"):
            continue
        raw_path = Path(str(asset.get("path")))
        candidates = [
            raw_path if raw_path.is_absolute() else library / raw_path,
            blob_dir / "assets" / raw_path.name,
            blob_dir / raw_path,
        ]
        match = next((candidate for candidate in candidates if candidate.exists() and candidate.suffix.lower() in IMAGE_SUFFIXES), None)
        if not match:
            continue
        try:
            relative = relpath(match.resolve(), library.resolve())
        except ValueError:
            continue
        if relative not in seen:
            seen.add(relative)
            resolved.append(relative)
    return resolved


def capture_frame_ocr(library: Path, blob_dir: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    frame_paths = [str(path) for path in (evidence.get("visual_frame_paths") or []) if path]
    if not frame_paths:
        return {"frame_ocr_status": "skipped", "error": "no visual frames available"}
    if not frame_ocr_ready(library):
        return {"frame_ocr_status": "skipped", "error": "ocr is not ready"}
    python = python_with_module("rapidocr_onnxruntime", library)
    if not python:
        return {"frame_ocr_status": "skipped", "error": "rapidocr_onnxruntime not available"}
    json_path = blob_dir / "frame-ocr.json"
    md_path = blob_dir / "frame-ocr.md"
    input_path = blob_dir / "frame-ocr-input.json"
    write_json(
        input_path,
        {
            "frames": [
                {
                    "frame_path": frame_path,
                    "timestamp": (evidence.get("visual_frame_timestamp_map") or {}).get(frame_path),
                }
                for frame_path in frame_paths
            ]
        },
    )
    code = r'''
import json
import sys
from pathlib import Path
from rapidocr_onnxruntime import RapidOCR

library, input_path, json_path, md_path = sys.argv[1:]
base = Path(library)
input_payload = json.loads(Path(input_path).read_text(encoding="utf-8"))
ocr = RapidOCR()
records = []
lines = ["# Frame OCR", ""]
for frame_input in input_payload.get("frames") or []:
    rel = str(frame_input.get("frame_path") or "")
    timestamp = frame_input.get("timestamp")
    frame = base / rel
    frame_records = []
    try:
        result, elapse = ocr(str(frame))
    except Exception as exc:
        records.append({"frame_path": rel, "timestamp": timestamp, "status": "failed", "error": str(exc), "texts": []})
        lines.extend([f"## {rel}", "", f"- OCR failed: {exc}", ""])
        continue
    for item in result or []:
        box, text, confidence = item
        frame_records.append({"text": str(text), "confidence": float(confidence), "box": box})
    records.append({"frame_path": rel, "timestamp": timestamp, "status": "saved", "texts": frame_records})
    label = f"{timestamp:.2f}s" if isinstance(timestamp, (int, float)) else "timestamp pending"
    lines.extend([f"## {rel} ({label})", ""])
    if frame_records:
        for entry in frame_records:
            lines.append(f"- {entry['text']} ({entry['confidence']:.3f})")
    else:
        lines.append("- no text detected")
    lines.append("")
Path(json_path).write_text(json.dumps({"frames": records}, ensure_ascii=False, indent=2), encoding="utf-8")
Path(md_path).write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
'''
    try:
        result = subprocess.run(
            [python, "-c", code, str(library), str(input_path), str(json_path), str(md_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=420,
        )
    except Exception as exc:  # noqa: BLE001
        return {"frame_ocr_status": "failed", "error": str(exc)}
    if result.returncode != 0 or not md_path.exists() or not json_path.exists():
        return {"frame_ocr_status": "failed", "error": (result.stderr or result.stdout or "frame OCR failed").strip()[-1600:]}
    try:
        records = json.loads(json_path.read_text(encoding="utf-8")).get("frames") or []
    except (OSError, json.JSONDecodeError, AttributeError):
        return {"frame_ocr_status": "failed", "error": "frame OCR result JSON is invalid"}
    frame_count = len(frame_paths)
    success_count = len([record for record in records if isinstance(record, dict) and record.get("status") == "saved"])
    failed_count = max(0, frame_count - success_count)
    text = md_path.read_text(encoding="utf-8")
    return {
        "frame_ocr_status": "saved" if frame_count > 0 and failed_count == 0 else "partial",
        "frame_ocr_text_path": relpath(md_path, library),
        "frame_ocr_json_path": relpath(json_path, library),
        "frame_ocr_text_chars": len(text),
        "frame_ocr_frame_count": frame_count,
        "frame_ocr_success_count": success_count,
        "frame_ocr_failed_count": failed_count,
    }


def capture_static_image_ocr(library: Path, blob_dir: Path, image_paths: list[str]) -> dict[str, Any]:
    if not image_paths:
        return {"image_ocr_status": "skipped", "error": "no saved images available"}
    if not frame_ocr_ready(library):
        return {"image_ocr_status": "skipped", "error": "ocr is not ready"}
    python = python_with_module("rapidocr_onnxruntime", library)
    tesseract = tesseract_executable(library)
    if not python and not tesseract:
        return {"image_ocr_status": "skipped", "error": "RapidOCR and Tesseract are not available"}
    input_path = blob_dir / "image-ocr-input.json"
    json_path = blob_dir / "image-ocr.json"
    md_path = blob_dir / "image-ocr.md"
    write_json(
        input_path,
        {"images": [{"image_path": path, "source_order": index} for index, path in enumerate(image_paths, start=1)]},
    )
    if tesseract and not python:
        language_result = subprocess.run(
            [tesseract, "--list-langs"],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        languages = set((language_result.stdout or "").splitlines())
        language = "chi_sim+eng" if {"chi_sim", "eng"}.issubset(languages) else ("eng" if "eng" in languages else "")
        records: list[dict[str, Any]] = []
        lines = ["# Image OCR", ""]
        success_count = 0
        for source_order, image_path in enumerate(image_paths, start=1):
            command = [tesseract, str(library / image_path), "stdout"]
            if language:
                command.extend(["-l", language])
            command.extend(["--psm", "6"])
            result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=90)
            text = result.stdout.strip()
            status = "saved" if result.returncode == 0 and text else "failed"
            if status == "saved":
                success_count += 1
            record = {
                "image_path": image_path,
                "source_order": source_order,
                "status": status,
                "engine": "tesseract",
                "language": language,
                "text": text,
                "texts": [{"text": line, "confidence": None} for line in text.splitlines() if line.strip()],
            }
            if status == "failed":
                record["error"] = (result.stderr or "Tesseract returned no text").strip()[-800:]
            records.append(record)
            lines.extend([f"## Image {source_order}: {image_path}", "", text or "- no text detected", ""])
        write_json(json_path, {"engine": "tesseract", "images": records})
        md_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        return {
            "image_ocr_status": "saved" if success_count == len(image_paths) else "partial",
            "image_ocr_text_path": relpath(md_path, library),
            "image_ocr_json_path": relpath(json_path, library),
            "image_ocr_text_chars": len(md_path.read_text(encoding="utf-8")),
            "image_ocr_engine": "tesseract",
        }

    code = r'''
import json
import sys
from pathlib import Path
from rapidocr_onnxruntime import RapidOCR

library, input_path, json_path, md_path = sys.argv[1:]
base = Path(library)
inputs = json.loads(Path(input_path).read_text(encoding="utf-8"))
ocr = RapidOCR()
records = []
lines = ["# Image OCR", ""]
for image in inputs.get("images") or []:
    rel = str(image.get("image_path") or "")
    source_order = image.get("source_order")
    texts = []
    try:
        result, elapse = ocr(str(base / rel))
    except Exception as exc:
        records.append({"image_path": rel, "source_order": source_order, "status": "failed", "error": str(exc), "texts": []})
        lines.extend([f"## Image {source_order}: {rel}", "", f"- OCR failed: {exc}", ""])
        continue
    for item in result or []:
        box, text, confidence = item
        texts.append({"text": str(text), "confidence": float(confidence), "box": box})
    records.append({"image_path": rel, "source_order": source_order, "status": "saved", "texts": texts})
    lines.extend([f"## Image {source_order}: {rel}", ""])
    lines.extend([f"- {entry['text']} ({entry['confidence']:.3f})" for entry in texts] or ["- no text detected"])
    lines.append("")
Path(json_path).write_text(json.dumps({"images": records}, ensure_ascii=False, indent=2), encoding="utf-8")
Path(md_path).write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
'''
    try:
        result = subprocess.run(
            [python, "-c", code, str(library), str(input_path), str(json_path), str(md_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=420,
        )
    except Exception as exc:  # noqa: BLE001
        return {"image_ocr_status": "failed", "error": str(exc)}
    if result.returncode != 0 or not json_path.exists():
        return {"image_ocr_status": "failed", "error": (result.stderr or result.stdout or "image OCR failed").strip()[-1600:]}
    return {
        "image_ocr_status": "saved",
        "image_ocr_text_path": relpath(md_path, library),
        "image_ocr_json_path": relpath(json_path, library),
        "image_ocr_text_chars": len(md_path.read_text(encoding="utf-8")),
        "image_ocr_engine": "rapidocr",
    }


def enrich_static_image_evidence(library: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    blob_rel = str(evidence.get("blob_dir") or "")
    if not blob_rel:
        return evidence
    blob_dir = library / blob_rel
    image_paths = resolve_saved_image_paths(library, blob_dir, list(evidence.get("assets") or []))
    evidence["image_paths"] = image_paths
    evidence["image_count"] = len(image_paths)
    if evidence.get("platform") == "youtube" and os.environ.get("CONTENT_INTAKE_LINK_CAPTURE") == "1":
        evidence["image_ocr_status"] = "skipped_video_cover"
        return evidence
    if not image_paths:
        evidence["image_ocr_status"] = "skipped"
        return evidence
    if evidence.get("capture_method") == "wechat_js_content":
        raw = read_blob_text(library, str(evidence.get("raw_text_path") or ""))
        native_text = re.sub(r"!\[[^\]]*\]\(<[^>]+>\)", "", raw).strip()
        if len(native_text) >= 180:
            # Native prose and original charts are stronger evidence than automatic photo OCR.
            # Explicit OCR requests can still call capture_static_image_ocr directly.
            evidence["image_ocr_status"] = "skipped_native_article_text"
            return evidence
    ocr = capture_static_image_ocr(library, blob_dir, image_paths)
    evidence.update({key: value for key, value in ocr.items() if key != "error"})
    if ocr.get("error"):
        evidence["image_ocr_error"] = ocr["error"]
    completeness = str(evidence.get("capture_completeness") or "")
    if "ordered_images" not in completeness:
        evidence["capture_completeness"] = (completeness + "_ordered_images").strip("_")
    if ocr.get("image_ocr_status") == "saved" and "image_ocr" not in str(evidence.get("capture_completeness") or ""):
        evidence["capture_completeness"] = (str(evidence.get("capture_completeness") or "") + "_image_ocr").strip("_")
    return evidence


def merge_frame_ocr_into_evidence(library: Path, evidence: dict[str, Any], ocr: dict[str, Any]) -> dict[str, Any]:
    status = ocr.get("frame_ocr_status") or ocr.get("status") or "skipped"
    evidence["frame_ocr_status"] = status
    if ocr.get("error"):
        evidence["frame_ocr_error"] = ocr.get("error")
    for key in (
        "frame_ocr_text_path",
        "frame_ocr_json_path",
        "frame_ocr_text_chars",
        "frame_ocr_frame_count",
        "frame_ocr_success_count",
        "frame_ocr_failed_count",
    ):
        if key in ocr:
            evidence[key] = ocr[key]
    if status != "saved":
        return evidence
    evidence["evidence_quality"] = (evidence.get("evidence_quality") or "source_evidence") + "_ocr"
    completeness = evidence.get("capture_completeness") or ""
    if "frame_ocr" not in completeness:
        evidence["capture_completeness"] = (completeness + "_frame_ocr").strip("_")
    return evidence


def create_visual_storyboard(library: Path, blob_dir: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    frame_paths = [str(path) for path in (evidence.get("visual_frame_paths") or []) if path]
    if not frame_paths:
        return {"visual_storyboard_status": "skipped", "error": "no visual frames available"}
    ocr_by_frame: dict[str, list[str]] = {}
    ocr_json_path = evidence.get("frame_ocr_json_path")
    if ocr_json_path:
        path = library / str(ocr_json_path)
        if path.exists():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                for frame in payload.get("frames") or []:
                    frame_path = str(frame.get("frame_path") or "")
                    texts = []
                    for entry in frame.get("texts") or []:
                        text = str(entry.get("text") or "").strip()
                        confidence = entry.get("confidence")
                        if text:
                            texts.append(f"{text} ({float(confidence):.3f})" if isinstance(confidence, (int, float)) else text)
                    if frame_path:
                        ocr_by_frame[frame_path] = texts
            except Exception:
                ocr_by_frame = {}
    storyboard_path = blob_dir / "visual-storyboard.md"
    timestamp_map = evidence.get("visual_frame_timestamp_map") or {}
    lines = [
        "# Visual Storyboard",
        "",
        f"Generated: {utc_now()}",
        "",
        "> This is evidence from sampled keyframes. It is not full-frame-by-frame video understanding.",
        "",
    ]
    for index, frame_path in enumerate(frame_paths, start=1):
        timestamp = timestamp_map.get(frame_path)
        label = f"{float(timestamp):.2f}s" if isinstance(timestamp, (int, float)) else "timestamp pending"
        lines.extend([f"## Frame {index:02d} ({label})", "", f"- Image: `{frame_path}`", f"- Timestamp: {label}"])
        ocr_lines = ocr_by_frame.get(frame_path) or []
        if ocr_lines:
            lines.append("- OCR:")
            lines.extend(f"  - {text}" for text in ocr_lines)
        else:
            lines.append("- OCR: no text detected or OCR not available")
        lines.append("")
    storyboard_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    return {
        "visual_storyboard_status": "saved",
        "visual_storyboard_path": relpath(storyboard_path, library),
        "visual_storyboard_frame_count": len(frame_paths),
    }


def merge_visual_storyboard_into_evidence(evidence: dict[str, Any], storyboard: dict[str, Any]) -> dict[str, Any]:
    status = storyboard.get("visual_storyboard_status") or storyboard.get("status") or "skipped"
    evidence["visual_storyboard_status"] = status
    if storyboard.get("error"):
        evidence["visual_storyboard_error"] = storyboard.get("error")
    if status != "saved":
        return evidence
    evidence["visual_storyboard_path"] = storyboard.get("visual_storyboard_path", "")
    evidence["visual_storyboard_frame_count"] = storyboard.get("visual_storyboard_frame_count", 0)
    completeness = evidence.get("capture_completeness") or ""
    if "visual_storyboard" not in completeness:
        evidence["capture_completeness"] = (completeness + "_visual_storyboard").strip("_")
    return evidence


def enrich_visual_evidence(library: Path, blob_dir: Path, evidence: dict[str, Any], frames: dict[str, Any]) -> dict[str, Any]:
    evidence = merge_visual_frames_into_evidence(evidence, frames)
    ocr = capture_frame_ocr(library, blob_dir, evidence)
    evidence = merge_frame_ocr_into_evidence(library, evidence, ocr)
    storyboard = create_visual_storyboard(library, blob_dir, evidence)
    evidence = merge_visual_storyboard_into_evidence(evidence, storyboard)
    return evidence


def merge_transcript_into_evidence(library: Path, evidence: dict[str, Any], transcript: dict[str, Any]) -> dict[str, Any]:
    if transcript.get("transcript_status") != "saved" or not transcript.get("transcript_text_path"):
        evidence["transcript_status"] = transcript.get("transcript_status") or transcript.get("status") or "skipped"
        if transcript.get("error") or transcript.get("transcript_error"):
            evidence["transcript_error"] = transcript.get("error") or transcript.get("transcript_error")
        return evidence
    evidence["transcript_status"] = "saved"
    evidence["transcript_text_path"] = transcript.get("transcript_text_path")
    evidence["transcript_original_path"] = transcript.get("transcript_original_path", "")
    evidence["transcript_json_path"] = transcript.get("transcript_json_path")
    evidence["transcript_chars"] = transcript.get("transcript_chars", 0)
    evidence["asr_model"] = transcript.get("model", "")
    evidence["transcript_language"] = transcript.get("transcript_language", "")
    evidence["transcript_text_variant"] = transcript.get("transcript_text_variant", "")
    evidence["translation_status"] = transcript.get("translation_status", "")
    evidence["translation_model"] = transcript.get("translation_model", {})
    evidence["audio_path"] = transcript.get("path", "")
    evidence["evidence_quality"] = (evidence.get("evidence_quality") or "source_evidence") + "_asr"
    completeness = evidence.get("capture_completeness") or ""
    if "asr_transcript" not in completeness:
        evidence["capture_completeness"] = (completeness + "_asr_transcript").strip("_")
    return evidence


def capture_evidence(library: Path, item_id: str, version: int, url: str, max_assets: int) -> dict[str, Any]:
    blob_dir = library / "blobs" / item_id / f"v{version:03d}"
    blob_dir.mkdir(parents=True, exist_ok=True)
    ytdlp_path = blob_dir / "yt-dlp.json"
    url = normalize_xhs_source_url(url)
    platform_hint = detect_platform(url)
    prefetched_response: tuple[bytes, str, dict[str, str]] | None = None
    if is_local_media_uri(url):
        local_media_evidence = capture_local_media_evidence(library, blob_dir, url, max_assets)
        if local_media_evidence:
            return local_media_evidence
    if is_remote_media_url(url):
        remote_media_evidence = capture_remote_media_evidence(library, blob_dir, url, max_assets)
        if remote_media_evidence:
            return remote_media_evidence
    ytdlp_platforms = {"youtube", "bilibili", "douyin", "tiktok", "wechat-video-account", "web-video"}
    ytdlp_metadata = run_ytdlp(url, ytdlp_path, library) if platform_hint in ytdlp_platforms else None
    ytdlp_error_path = ytdlp_path.with_name("yt-dlp-error.json")
    if platform_hint == "bilibili":
        bilibili_evidence = capture_bilibili_public_evidence(library, blob_dir, url, max_assets)
        if bilibili_evidence:
            if ytdlp_metadata:
                bilibili_evidence["yt_dlp_path"] = relpath(ytdlp_path, library)
                bilibili_evidence["yt_dlp_available"] = True
                bilibili_evidence["yt_dlp_auth_mode"] = yt_dlp_auth_summary(library).get("mode", "")
                bilibili_evidence["title"] = bilibili_evidence.get("title") or str(ytdlp_metadata.get("title") or "")
                bilibili_evidence["author"] = bilibili_evidence.get("author") or str(ytdlp_metadata.get("uploader") or ytdlp_metadata.get("channel") or "")
                bilibili_evidence["capture_completeness"] = "metadata_description_cover_first_frame_ytdlp_metadata"
            transcript = maybe_capture_audio_transcript(library, blob_dir, url)
            bilibili_evidence = merge_transcript_into_evidence(library, bilibili_evidence, transcript)
            frames = maybe_capture_visual_frames(library, blob_dir, url)
            bilibili_evidence = enrich_visual_evidence(library, blob_dir, bilibili_evidence, frames)
            return bilibili_evidence
    if platform_hint == "youtube":
        youtube_evidence = capture_youtube_evidence(library, blob_dir, url, ytdlp_metadata, ytdlp_path, max_assets)
        if youtube_evidence:
            return youtube_evidence
    if platform_hint == "xiaohongshu":
        xhs_evidence = capture_xhs_downloader_evidence(library, blob_dir, url, max_assets)
        if xhs_evidence:
            return xhs_evidence
        host = urllib.parse.urlsplit(url).netloc.lower()
        if "xhslink.cn" in host or "xhslink.com" in host:
            try:
                prefetched_response = fetch_url(url)
            except Exception:
                prefetched_response = None
            if prefetched_response:
                redirected_url = prefetched_response[1]
                if redirected_url != url and detect_platform(redirected_url) == "xiaohongshu":
                    xhs_evidence = capture_xhs_downloader_evidence(
                        library,
                        blob_dir,
                        redirected_url,
                        max_assets,
                    )
                    if xhs_evidence:
                        return xhs_evidence
    if ytdlp_metadata and platform_hint in {"douyin", "tiktok", "web-video"}:
        ytdlp_evidence = capture_ytdlp_video_evidence(
            library,
            blob_dir,
            url,
            platform_hint,
            ytdlp_metadata,
            ytdlp_path,
            max_assets,
        )
        if ytdlp_evidence:
            return ytdlp_evidence
    if platform_hint == "douyin" and not ytdlp_metadata:
        f2_evidence = capture_f2_douyin_evidence(library, blob_dir, url, item_id, version, max_assets)
        if f2_evidence:
            return f2_evidence
    data, final_url, headers = prefetched_response or fetch_url(url)
    text = decode_bytes(data, headers)
    content_type = headers.get("content-type", "")
    is_html = "html" in content_type.lower() or re.search(r"<html|<!doctype html", text[:2000], flags=re.I)
    platform = detect_platform(final_url)
    title = ""
    author = ""
    source_description = ""
    published_at = ""
    clean_text = ""
    image_assets: list[dict[str, Any]] = []
    capture_method = ""
    wechat_body_extracted = False
    article_layout = None
    original_layout_path = ""
    decoration_paths: list[str] = []
    if is_html:
        source_path = blob_dir / "source.html"
        source_path.write_text(text, encoding="utf-8")
        title = extract_title(text)
        author = extract_author(text)
        description = extract_description(text)
        if platform == "wechat-official-account" or (url.startswith("file:") and re.search(r'id=[\"\']js_content[\"\']', text)):
            platform = "wechat-official-account"
            article_layout = Article(text, final_url)
            article_title = extract_element_text(text, "activity-name")
            article_text, image_urls = article_layout.markdown(), article_layout.images
            if article_text:
                title = article_title or title
                author = extract_wechat_account_name(text) or author
                published_match = re.search(r"\b(?:createTime|create_time)\s*[:=]\s*['\"](\d{4}-\d{2}-\d{2} \d{2}:\d{2})['\"]", text)
                published_at = published_match.group(1) if published_match else ""
                clean_text = article_text
                wechat_body_extracted = True
                capture_method = "wechat_js_content"
            else:
                image_urls = extract_image_urls(text, final_url)
        elif platform == "xiaohongshu":
            note_detail = extract_xiaohongshu_note_detail(text, final_url)
            if note_detail:
                title = str(note_detail.get("title") or title)
                author = str(note_detail.get("author") or author)
                source_description = str(note_detail.get("description") or "")
                published_at = str(note_detail.get("published_at") or "")
                clean_text = source_description
                image_urls = [str(value) for value in note_detail.get("image_urls") or [] if value]
                capture_method = "xiaohongshu_initial_state"
            else:
                # A page-wide image scan mostly returns brand chrome, avatars,
                # and navigation assets when the note detail is unavailable.
                image_urls = []
        else:
            article_layout = Article(text, final_url, target="generic")
            if article_layout.body:
                clean_text = article_layout.markdown()
                image_urls = article_layout.images
                capture_method = "article_html"
            else:
                image_urls = extract_image_urls(text, final_url)
        if not clean_text and platform != "xiaohongshu":
            semantic_body = extract_semantic_article_text(text)
            if len(semantic_body) >= 80:
                clean_text = semantic_body
                capture_method = "article_html"
            else:
                extractor = TextExtractor()
                extractor.feed(text)
                clean_text = extractor.text()
                capture_method = "generic_full_page_html"
        if description and not wechat_body_extracted:
            source_description = source_description or description
            if platform != "xiaohongshu" and capture_method != "article_html" and description not in clean_text:
                clean_text = (description + "\n\n" + clean_text).strip()
        image_assets = download_assets(image_urls, blob_dir / "assets", final_url, max_assets)
        if article_layout and article_layout.body:
            layout_html = article_layout.original_layout(title)
            for asset in image_assets:
                if asset.get("status") == "saved":
                    local_path = relpath(blob_dir / "assets" / asset["path"], library)
                    clean_text = clean_text.replace(f"(<{asset['url']}>)", f"(<{local_path}>)")
                    # Inline HTML (tables) and original layout use escaped attributes.
                    clean_text = clean_text.replace('src="' + html.escape(asset['url'], quote=True) + '"', 'src="' + local_path + '"')
                    layout_html = layout_html.replace('src="' + html.escape(asset['url'], quote=True) + '"', 'src="' + local_path + '"')
                    if asset['url'] in article_layout.decoration_urls:
                        decoration_paths.append(local_path)
            layout_path = blob_dir / "original-layout.html"
            layout_path.write_text(layout_html, encoding="utf-8")
            original_layout_path = relpath(layout_path, library)

    else:
        source_path = blob_dir / "source.bin"
        source_path.write_bytes(data)
        clean_text = text if content_type.startswith("text/") else ""
    if ytdlp_metadata:
        title = title or str(ytdlp_metadata.get("title") or "")
        author = author or str(ytdlp_metadata.get("uploader") or ytdlp_metadata.get("channel") or "")
    if not clean_text and ytdlp_metadata:
        clean_text = "\n".join(
            str(ytdlp_metadata.get(key) or "")
            for key in ["title", "description", "uploader", "channel", "duration_string"]
            if ytdlp_metadata.get(key)
        ).strip()
    ytdlp_error_text = ""
    if not ytdlp_metadata and platform_hint in ytdlp_platforms and ytdlp_error_path.exists():
        try:
            ytdlp_error_payload = json.loads(ytdlp_error_path.read_text(encoding="utf-8"))
            ytdlp_error_text = (
                str(ytdlp_error_payload.get("stderr_tail") or ytdlp_error_payload.get("error") or "")
                .strip()
                .splitlines()[-1]
            )
        except Exception:
            ytdlp_error_text = ytdlp_error_path.read_text(encoding="utf-8", errors="replace")[-800:]
    raw_path = blob_dir / "raw.md"
    raw_path.write_text(clean_text, encoding="utf-8")
    content_hash = sha256_text(clean_text or text or final_url, 16)
    evidence_quality = "wechat_article_body_html" if wechat_body_extracted else "html_text"
    capture_completeness = "structured_article_with_original_layout" if original_layout_path else "html_clean_text_assets"
    if article_layout and article_layout.media_count:
        capture_completeness += "_media_links_only"
    access_challenge = detect_access_challenge(clean_text, title)
    if platform == "xiaohongshu" and capture_method != "xiaohongshu_initial_state":
        if urllib.parse.urlsplit(final_url).path.rstrip("/") == "/login" or re.search(r"^log\s*in\b", title, re.I):
            access_challenge = "login_wall"
            source_description = ""
    if capture_method == "xiaohongshu_initial_state":
        evidence_quality = "xiaohongshu_structured_html"
        capture_completeness = "structured_note_description_ordered_images"
    elif is_html and len(clean_text.strip()) < 80 and not original_layout_path:
        evidence_quality = "thin_html_or_landing_page"
        capture_completeness = "metadata_or_landing_page_only"
    elif is_html and "Description:\n" in clean_text:
        evidence_quality = "html_meta_description"
        capture_completeness = "metadata_description_assets"
    elif is_html and capture_method == "generic_full_page_html":
        evidence_quality = "generic_full_page_unverified"
        capture_completeness = "full_page_text_boundary_unverified"
    if access_challenge:
        evidence_quality = f"access_challenge_{access_challenge}"
        capture_completeness = "access_challenge_only"
    evidence = {
        "final_url": final_url,
        "canonical_url": canonicalize_url(final_url),
        "platform": platform,
        "title": title or urllib.parse.urlsplit(final_url).netloc or item_id,
        "author": author,
        "description": source_description,
        "published_at": published_at,
        "content_type": content_type_for(platform, ytdlp_metadata),
        "content_hash": content_hash,
        "status": headers.get("status", ""),
        "blob_dir": relpath(blob_dir, library),
        "source_path": relpath(source_path, library),
        "raw_text_path": relpath(raw_path, library),
        "asset_count": len([asset for asset in image_assets if asset.get("status") == "saved"]),
        "assets": image_assets,
        "original_layout_path": original_layout_path,
        "decoration_paths": decoration_paths,
        "embedded_media_count": article_layout.media_count if article_layout else 0,
        "missing_asset_count": max(0, len(image_urls) - sum(a.get("status") == "saved" for a in image_assets)) if is_html else 0,
        "yt_dlp_path": relpath(ytdlp_path, library) if ytdlp_metadata else "",
        "yt_dlp_available": bool(ytdlp_metadata),
        "yt_dlp_auth_mode": yt_dlp_auth_summary(library).get("mode", "") if ytdlp_metadata or ytdlp_error_path.exists() else "",
        "yt_dlp_error_path": relpath(ytdlp_error_path, library) if ytdlp_error_path.exists() else "",
        "yt_dlp_error": ytdlp_error_text,
        "text_chars": len(clean_text),
        "evidence_quality": evidence_quality,
        "capture_completeness": capture_completeness,
        "access_challenge": access_challenge,
        "capture_method": capture_method,
    }
    if ytdlp_error_text and evidence.get("content_type") == "video":
        evidence["evidence_quality"] = (
            "video_metadata_unavailable"
            if evidence["evidence_quality"] in {"html_text", "generic_full_page_unverified", "thin_html_or_landing_page"}
            else f"{evidence['evidence_quality']}_yt_dlp_failed"
        )
        evidence["capture_completeness"] = (
            "public_page_plus_ytdlp_error"
            if evidence["capture_completeness"] in {"html_clean_text_assets", "full_page_text_boundary_unverified", "metadata_or_landing_page_only"}
            else f"{evidence['capture_completeness']}_yt_dlp_error"
        )
    if ytdlp_metadata and evidence.get("content_type") == "video":
        frames = maybe_capture_visual_frames(library, blob_dir, final_url)
        evidence = enrich_visual_evidence(library, blob_dir, evidence, frames)
    return evidence


def events_for_item(events: list[dict[str, Any]], item_id: str) -> list[dict[str, Any]]:
    return [event for event in events if event.get("item_id") == item_id]


def latest_event(item_events: list[dict[str, Any]], event_type: str) -> dict[str, Any] | None:
    matches = [event for event in item_events if event.get("type") == event_type]
    return matches[-1] if matches else None


def item_by_url_hash(events: list[dict[str, Any]], url_hash: str) -> str:
    for event in reversed(events):
        if event.get("url_hash") == url_hash and event.get("item_id"):
            return str(event["item_id"])
    return ""


def item_by_source_key(events: list[dict[str, Any]], source_key: str) -> str:
    if not source_key:
        return ""
    for event in reversed(events):
        if not event.get("item_id"):
            continue
        payload = event.get("payload") or {}
        candidates = [
            str(payload.get("source_key") or ""),
            str(payload.get("canonical_url") or ""),
            str(payload.get("final_url") or ""),
            str(payload.get("source_url") or ""),
            str(event.get("source_url") or ""),
        ]
        if any(source_key_for_url(candidate) == source_key for candidate in candidates if candidate):
            return str(event["item_id"])
    return ""


def latest_capture_payload(item_events: list[dict[str, Any]]) -> dict[str, Any]:
    capture = latest_event(item_events, "capture")
    if capture:
        return dict(capture.get("payload") or {})
    failed = latest_event(item_events, "capture_failed")
    if failed:
        return dict(failed.get("payload") or {})
    return {}


def item_dir_from_payload(library: Path, payload: dict[str, Any], item_id: str) -> Path:
    item_dir = payload.get("item_dir")
    if item_dir:
        return library / str(item_dir)
    return item_dir_for(library, item_id)


def read_blob_text(library: Path, relative_path: str) -> str:
    if not relative_path:
        return ""
    path = library / relative_path
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="utf-8", errors="replace")


def yaml_quote(value: Any) -> str:
    text = str(value if value is not None else "")
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def collect_user_signals(item_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    seen_notes: set[str] = set()
    for event in item_events:
        payload = event.get("payload") or {}
        if event.get("type") == "capture" and payload.get("user_note"):
            note = str(payload.get("user_note") or "")
            if note in INTERNAL_SIGNAL_NOTES:
                continue
            if note not in seen_notes:
                seen_notes.add(note)
                signals.append(
                    {
                        "event_id": event.get("event_id"),
                        "timestamp": event.get("timestamp"),
                        "note": note,
                        "source": "capture",
                    }
                )
        if event.get("type") == "capture_failed" and payload.get("user_note"):
            note = str(payload.get("user_note") or "")
            if note in INTERNAL_SIGNAL_NOTES:
                continue
            if note not in seen_notes:
                seen_notes.add(note)
                signals.append(
                    {
                        "event_id": event.get("event_id"),
                        "timestamp": event.get("timestamp"),
                        "note": note,
                        "source": "pending_or_failed_capture",
                    }
                )
        if event.get("type") == "user_signal_added" and payload.get("note"):
            note = str(payload.get("note") or "")
            if note in INTERNAL_SIGNAL_NOTES:
                continue
            if note not in seen_notes:
                seen_notes.add(note)
                signals.append(
                    {
                        "event_id": event.get("event_id"),
                        "timestamp": event.get("timestamp"),
                        "note": note,
                        "source": "duplicate_or_followup",
                    }
                )
    return signals


def latest_analysis(item_events: list[dict[str, Any]]) -> dict[str, Any]:
    latest_capture_index = max(
        (index for index, event in enumerate(item_events) if event.get("type") == "capture"),
        default=-1,
    )
    return merge_analysis_event_payloads(item_events[latest_capture_index + 1 :])


def analysis_completion(payload: dict[str, Any], analysis: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    required = required_analysis_roles(payload, config)
    completed = set(str(role) for role in (analysis.get("analysis_roles_completed") or []))
    if "legacy" in completed:
        completed.add("text")
    if "final_review" in completed:
        completed.add("review")
    missing = sorted(required - completed)
    if not analysis:
        status = "pending"
    elif missing:
        status = "partial"
    else:
        status = "completed"
    return {"status": status, "required_roles": sorted(required), "completed_roles": sorted(completed), "missing_roles": missing}


def profile_analysis_contract(role: str, config: dict[str, Any]) -> dict[str, Any]:
    contract = dict(analysis_output_contract(role))
    if role in {"text", "review"}:
        contract["claim_evidence_ids"] = {
            "structure": [["ev-..."]],
            "reusable_material": [["ev-..."]],
            "candidate_use_cases": [["ev-..."]],
            "cautions": [["ev-..."]],
        }
    if role == "review" and not capability_profile_allows_semantic_vision(config):
        for key in ("visual_summary", "visual_summary_evidence_ids", "timeline", "page_analysis"):
            contract.pop(key, None)
    return contract


def profile_limitations(config: dict[str, Any], facts: dict[str, Any], completed_roles: list[str] | set[str]) -> list[str]:
    if (
        not capability_profile_allows_semantic_vision(config)
        and str(facts.get("content_type") or "") in {"video", "social-note"}
        and (str(facts.get("content_type") or "") == "video" or int(facts.get("image_count") or 0) > 0)
    ):
        return [
            "OCR-only profile: transcript and OCR evidence may be summarized, but semantic visual claims and vision-complete status are unavailable."
        ]
    return []


def project_item(library: Path, item_id: str) -> Path:
    events = load_events(library)
    item_events = events_for_item(events, item_id)
    if not item_events:
        raise SystemExit(f"No events found for item_id: {item_id}")
    payload = latest_capture_payload(item_events)
    item_dir = item_dir_from_payload(library, payload, item_id)
    item_dir.mkdir(parents=True, exist_ok=True)
    signals = collect_user_signals(item_events)
    analysis = latest_analysis(item_events)
    config = load_model_config(library)
    completion = analysis_completion(payload, analysis, config)
    failed = latest_event(item_events, "capture_failed")
    capture = latest_event(item_events, "capture")
    latest_failure_payload: dict[str, Any] = {}
    latest_failure_after_capture = False
    if failed:
        latest_failure_after_capture = not capture or str(failed.get("timestamp") or "") > str(capture.get("timestamp") or "")
        if latest_failure_after_capture:
            latest_failure_payload = dict(failed.get("payload") or {})
    raw_text = read_blob_text(library, str(payload.get("raw_text_path") or ""))
    blob_dir_value = str(payload.get("blob_dir") or "")
    blob_dir = library / blob_dir_value if blob_dir_value else library / "blobs" / item_id / "projection"
    evidence_index = build_evidence_index(
        library,
        blob_dir,
        raw_text_path=str(payload.get("raw_text_path") or ""),
        transcript_json_path=str(payload.get("transcript_json_path") or ""),
        frame_ocr_json_path=str(payload.get("frame_ocr_json_path") or ""),
        visual_frame_paths=[str(path) for path in (payload.get("visual_frame_paths") or []) if path],
        visual_frame_timestamp_map={
            str(path): float(timestamp)
            for path, timestamp in (payload.get("visual_frame_timestamp_map") or {}).items()
            if isinstance(timestamp, (int, float))
        },
        image_paths=[str(path) for path in (payload.get("image_paths") or []) if path],
        image_ocr_json_path=str(payload.get("image_ocr_json_path") or ""),
    )
    evidence_index_path = relpath(blob_dir / "evidence-index.json", library)
    source_json = {
        "item_id": item_id,
        "projection_generated_at": utc_now(),
        "distribution": str(config.get("distribution") or capability_profile(config).get("distribution") or DEFAULT_DISTRIBUTION),
        "capability_profile": capability_profile_name(config),
        "content_facts": {
            "title": payload.get("title", item_id),
            "platform": payload.get("platform", detect_platform(payload.get("canonical_url") or payload.get("source_url") or "")),
            "source_url": payload.get("source_url") or (capture or failed or {}).get("source_url", ""),
            "canonical_url": payload.get("canonical_url", ""),
            "final_url": payload.get("final_url", ""),
            "author": payload.get("author", ""),
            "description": payload.get("description", ""),
            "published_at": payload.get("published_at", ""),
            "content_type": payload.get("content_type", "unknown"),
            "captured_at": (capture or failed or {}).get("timestamp", ""),
            "content_hash": payload.get("content_hash", ""),
            "blob_dir": payload.get("blob_dir", ""),
            "raw_text_path": payload.get("raw_text_path", ""),
            "evidence_index_path": evidence_index_path,
            "content_path": relpath(item_dir / "content.md", library),
            "source_path": payload.get("source_path", ""),
            "original_layout_path": payload.get("original_layout_path", ""),
            "decoration_paths": payload.get("decoration_paths", []),
            "embedded_media_count": payload.get("embedded_media_count", 0),
            "asset_count": payload.get("asset_count", 0),
            "missing_asset_count": payload.get("missing_asset_count", 0),
            "image_count": payload.get("image_count", 0),
            "image_paths": payload.get("image_paths", []),
            "image_ocr_status": payload.get("image_ocr_status", ""),
            "image_ocr_text_path": payload.get("image_ocr_text_path", ""),
            "image_ocr_json_path": payload.get("image_ocr_json_path", ""),
            "image_ocr_text_chars": payload.get("image_ocr_text_chars", 0),
            "text_chars": payload.get("text_chars", 0),
            "capture_method": payload.get("capture_method", ""),
            "platform_capability_state": payload.get("platform_capability_state", ""),
            "evidence_quality": payload.get("evidence_quality", ""),
            "capture_completeness": payload.get("capture_completeness", ""),
            "subtitle_state": payload.get("subtitle_state", ""),
            "source_key": payload.get("source_key", ""),
            "yt_dlp_auth_mode": payload.get("yt_dlp_auth_mode", ""),
            "yt_dlp_error_path": payload.get("yt_dlp_error_path", ""),
            "yt_dlp_error": payload.get("yt_dlp_error", ""),
            "transcript_status": payload.get("transcript_status", ""),
            "transcript_text_path": payload.get("transcript_text_path", ""),
            "transcript_original_path": payload.get("transcript_original_path", ""),
            "transcript_json_path": payload.get("transcript_json_path", ""),
            "transcript_chars": payload.get("transcript_chars", 0),
            "asr_model": payload.get("asr_model", ""),
            "transcript_language": payload.get("transcript_language", ""),
            "transcript_text_variant": payload.get("transcript_text_variant", ""),
            "translation_status": payload.get("translation_status", ""),
            "translation_model": payload.get("translation_model", {}),
            "audio_status": payload.get("audio_status", "saved" if payload.get("audio_path") else ""),
            "audio_path": payload.get("audio_path", ""),
            "audio_bytes": payload.get("audio_bytes", 0),
            "audio_error": payload.get("audio_error", ""),
            "visual_frame_status": payload.get("visual_frame_status", ""),
            "visual_frame_dir": payload.get("visual_frame_dir", ""),
            "visual_frame_count": payload.get("visual_frame_count", 0),
            "visual_frame_paths": payload.get("visual_frame_paths", []),
            "visual_frame_timestamps": payload.get("visual_frame_timestamps", []),
            "visual_frame_timestamp_map": payload.get("visual_frame_timestamp_map", {}),
            "visual_source_video_path": payload.get("visual_source_video_path", ""),
            "visual_frame_manifest_path": payload.get("visual_frame_manifest_path", ""),
            "media_duration": payload.get("media_duration", 0.0),
            "visual_coverage_status": payload.get("visual_coverage_status", ""),
            "visual_coverage_max_gap": payload.get("visual_coverage_max_gap"),
            "visual_coverage_required_gap": payload.get("visual_coverage_required_gap"),
            "frame_ocr_status": payload.get("frame_ocr_status", ""),
            "frame_ocr_text_path": payload.get("frame_ocr_text_path", ""),
            "frame_ocr_json_path": payload.get("frame_ocr_json_path", ""),
            "frame_ocr_text_chars": payload.get("frame_ocr_text_chars", 0),
            "frame_ocr_frame_count": payload.get("frame_ocr_frame_count", 0),
            "frame_ocr_success_count": payload.get("frame_ocr_success_count", 0),
            "frame_ocr_failed_count": payload.get("frame_ocr_failed_count", 0),
            "visual_storyboard_status": payload.get("visual_storyboard_status", ""),
            "visual_storyboard_path": payload.get("visual_storyboard_path", ""),
            "visual_storyboard_frame_count": payload.get("visual_storyboard_frame_count", 0),
            "access_challenge": payload.get("access_challenge", ""),
            "capture_method": payload.get("capture_method", ""),
            "f2_status": payload.get("f2_status", ""),
            "f2_output_root": payload.get("f2_output_root", ""),
            "f2_run_manifest": payload.get("f2_run_manifest", ""),
            "f2_cookie_source_mode": payload.get("f2_cookie_source_mode", ""),
            "latest_failure_at": failed.get("timestamp", "") if latest_failure_after_capture else "",
            "latest_failure_error": latest_failure_payload.get("error", ""),
            "latest_failure_next_step": latest_failure_payload.get("next_step", ""),
            "latest_failure_f2_status": latest_failure_payload.get("f2_status", ""),
            "latest_failure_f2_run_manifest": latest_failure_payload.get("f2_run_manifest", ""),
        },
        "user_signal": signals,
        "agent_inference": analysis.get("agent_inference", []),
        "analysis": analysis,
        "status": "captured" if capture else "failed" if failed else "pending",
        "analysis_status": completion["status"],
        "analysis_required_roles": completion["required_roles"],
        "analysis_completed_roles": completion["completed_roles"],
        "analysis_missing_roles": completion["missing_roles"],
        "event_ids": [event.get("event_id") for event in item_events],
    }
    source_json["limitations"] = profile_limitations(config, source_json["content_facts"], completion["completed_roles"])
    verification = evaluate_capture_source(source_json)
    source_json["verification_status"] = verification.get("verification_status") or "not_verified"
    if verification.get("limitations"):
        source_json["limitations"] = list(dict.fromkeys(source_json["limitations"] + list(verification["limitations"])))
    (item_dir / "source.json").write_text(json.dumps(source_json, ensure_ascii=False, indent=2), encoding="utf-8")
    (item_dir / "content.md").write_text(build_content_markdown(item_id, source_json, evidence_index), encoding="utf-8")
    note = build_note_markdown(item_id, source_json, raw_text)
    (item_dir / "note.md").write_text(note, encoding="utf-8")
    if failed:
        error_md = build_error_markdown(failed)
        (item_dir / "errors.md").write_text(error_md, encoding="utf-8")
    return item_dir / "note.md"


def build_note_markdown(item_id: str, source: dict[str, Any], raw_text: str) -> str:
    facts = source["content_facts"]
    analysis = source.get("analysis") or {}
    signals = source.get("user_signal") or []
    tags = analysis.get("tags") or []
    user_intent = "\n".join(f"- {signal.get('note')}" for signal in signals) if signals else "未提供"
    summary = analysis.get("summary") or "pending"
    summary_evidence_ids = [str(value) for value in (analysis.get("summary_evidence_ids") or []) if value]
    claim_evidence_ids = analysis.get("claim_evidence_ids") if isinstance(analysis.get("claim_evidence_ids"), dict) else {}

    def rendered_claim_list(field: str) -> tuple[list[Any], list[list[str]]]:
        values = analysis.get(field)
        references = claim_evidence_ids.get(field)
        if not isinstance(values, list) or not values:
            return ["pending"], [[]]
        if not isinstance(references, list) or len(references) != len(values):
            return ["pending"], [[]]
        normalized = [
            [str(reference) for reference in claim_references if reference]
            if isinstance(claim_references, list)
            else []
            for claim_references in references
        ]
        if any(not claim_references for claim_references in normalized):
            return ["pending"], [[]]
        return values, normalized

    structure, structure_evidence = rendered_claim_list("structure")
    key_units = analysis.get("key_units") or ["pending"]
    reusable, reusable_evidence = rendered_claim_list("reusable_material")
    use_cases, use_case_evidence = rendered_claim_list("candidate_use_cases")
    cautions, caution_evidence = rendered_claim_list("cautions")
    ocr_only = source.get("capability_profile") == "windows-claude-xhs-ocr"
    visual_summary = "" if ocr_only else str(analysis.get("visual_summary") or "").strip()
    visual_summary_evidence_ids = [] if ocr_only else [str(value) for value in (analysis.get("visual_summary_evidence_ids") or []) if value]
    timeline = [] if ocr_only else analysis.get("timeline") if isinstance(analysis.get("timeline"), list) else []
    page_analysis = [] if ocr_only else analysis.get("page_analysis") if isinstance(analysis.get("page_analysis"), list) else []
    limitations = [str(value) for value in (source.get("limitations") or []) if value]
    visual_section = ""
    if visual_summary or timeline:
        visual_lines = ["## 画面总结", "", visual_summary or "pending", ""]
        if visual_summary_evidence_ids:
            visual_lines.extend(["证据：" + ", ".join(f"`{value}`" for value in visual_summary_evidence_ids), ""])
        visual_lines.extend(["## 画面时间线", ""])
        if timeline:
            for entry in timeline:
                if not isinstance(entry, dict):
                    continue
                timestamp = entry.get("timestamp")
                label = f"{float(timestamp):.2f}s" if isinstance(timestamp, (int, float)) else "timestamp pending"
                evidence_ids = [str(value) for value in (entry.get("evidence_ids") or []) if value]
                suffix = f" (证据: {', '.join(f'`{value}`' for value in evidence_ids)})" if evidence_ids else ""
                visual_lines.append(f"- [{label}] {entry.get('description') or 'pending'}{suffix}")
        else:
            visual_lines.append("- pending")
        visual_section = "\n".join(visual_lines) + "\n\n"
    page_analysis_section = ""
    if page_analysis:
        page_lines = ["## 图片/PDF逐页解析", ""]
        for entry in page_analysis:
            if not isinstance(entry, dict):
                continue
            page = entry.get("page")
            title = str(entry.get("title") or "内容解析").strip()
            summary_text = str(entry.get("summary") or "pending").strip()
            evidence_ids = [str(value) for value in (entry.get("evidence_ids") or []) if value]
            page_lines.extend([f"### 第 {page} 页：{title}", "", summary_text, ""])
            if evidence_ids:
                page_lines.extend(["证据：" + ", ".join(f"`{value}`" for value in evidence_ids), ""])
        page_analysis_section = "\n".join(page_lines) + "\n"
    frontmatter = "\n".join(
        [
            "---",
            f"item_id: {yaml_quote(item_id)}",
            f"title: {yaml_quote(facts.get('title', item_id))}",
            f"platform: {yaml_quote(facts.get('platform', 'unknown'))}",
            f"source_url: {yaml_quote(facts.get('source_url', ''))}",
            f"canonical_url: {yaml_quote(facts.get('canonical_url', ''))}",
            f"content_type: {yaml_quote(facts.get('content_type', 'unknown'))}",
            f"captured_at: {yaml_quote(facts.get('captured_at', ''))}",
            f"analysis_status: {yaml_quote(source.get('analysis_status', 'pending'))}",
            f"tags: {json.dumps(tags, ensure_ascii=False)}",
            "---",
            "",
        ]
    )
    return (
        frontmatter
        + f"# {facts.get('title') or item_id}\n\n"
        + "## 基本信息\n\n"
        + f"- 平台：{facts.get('platform') or 'unknown'}\n"
        + f"- 作者：{facts.get('author') or 'unknown'}\n"
        + f"- 来源：{facts.get('source_url') or facts.get('canonical_url') or 'unknown'}\n"
        + f"- 内容类型：{facts.get('content_type') or 'unknown'}\n"
        + f"- 状态：{source.get('status')} / analysis {source.get('analysis_status')}\n"
        + f"- 验证：{source.get('verification_status') or 'not_verified'}\n"
        + "- 完整内容：[content.md](./content.md)\n\n"
        + ("## 限制\n\n" + bullets(limitations) + "\n" if limitations else "")
        + "## 用户当次意图\n\n"
        + f"{user_intent}\n\n"
        + "## 一句话摘要\n\n"
        + f"{summary}\n\n"
        + (f"证据：{', '.join(f'`{value}`' for value in summary_evidence_ids)}\n\n" if summary_evidence_ids else "")
        + "## 内容结构\n\n"
        + grounded_bullets(structure, structure_evidence)
        + "\n"
        + visual_section
        + page_analysis_section
        + "\n## 关键信息单元\n\n"
        + bullets(key_units)
        + "\n## 可复用素材\n\n"
        + grounded_bullets(reusable, reusable_evidence)
        + "\n## 候选使用场景\n\n"
        + grounded_bullets(use_cases, use_case_evidence)
        + "\n## 谨慎使用点\n\n"
        + grounded_bullets(cautions, caution_evidence)
        + "\n## 证据与关联素材\n\n"
        + f"- 证据索引：`{facts.get('evidence_index_path') or 'pending'}`\n"
        + "- 关联素材：pending\n"
    )


def build_error_markdown(event: dict[str, Any]) -> str:
    payload = event.get("payload") or {}
    return (
        "# Capture Failed\n\n"
        + f"- Timestamp: {event.get('timestamp')}\n"
        + f"- Source: {event.get('source_url')}\n"
        + f"- Error: {payload.get('error')}\n"
        + f"- Platform capability state: {payload.get('platform_capability_state', 'unknown')}\n"
        + f"- Next manual step: {payload.get('next_step', 'Open the source manually and provide accessible text/media.')}\n"
    )


def bullets(values: Any) -> str:
    if isinstance(values, str):
        values = [values]
    if not values:
        values = ["pending"]
    rendered: list[str] = []
    for value in values:
        if isinstance(value, dict):
            text = value.get("text") or value.get("description") or json.dumps(value, ensure_ascii=False)
            evidence_ids = [str(item) for item in (value.get("evidence_ids") or []) if item]
            suffix = f" (证据: {', '.join(f'`{item}`' for item in evidence_ids)})" if evidence_ids else ""
            rendered.append(f"- {text}{suffix}\n")
        else:
            rendered.append(f"- {value}\n")
    return "".join(rendered)


def grounded_bullets(values: list[Any], evidence_ids: list[list[str]]) -> str:
    rendered: list[str] = []
    for value, references in zip(values, evidence_ids):
        suffix = f" (证据: {', '.join(f'`{reference}`' for reference in references)})" if references else ""
        rendered.append(f"- {value}{suffix}\n")
    return "".join(rendered)


def fenced(value: str) -> str:
    return f"```text\n{value}\n```\n"


def clean_sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    parts = re.split(r"(?<=[。！？.!?])\s+|(?<=[。！？])", text)
    return [part.strip() for part in parts if len(part.strip()) >= 8]


def keyword_candidates(text: str, user_notes: list[str]) -> list[str]:
    combined = " ".join(user_notes + [text[:4000]])
    latin = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", combined)
    chinese_chunks = re.split(r"[，。！？；：、,.!?:;\n\r\t ]+", combined)
    chinese = [chunk for chunk in chinese_chunks if 2 <= len(chunk) <= 14 and re.search(r"[\u4e00-\u9fff]", chunk)]
    stop = {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "before",
        "behind",
        "by",
        "can",
        "each",
        "for",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "so",
        "than",
        "the",
        "their",
        "then",
        "to",
        "with",
        "https",
        "http",
        "www",
        "com",
        "this",
        "that",
        "from",
        "have",
        "not",
        "pending",
    }
    counts: dict[str, int] = {}
    for value in latin + chinese:
        key = value.strip().lower()
        if key in stop or len(key) < 2:
            continue
        counts[key] = counts.get(key, 0) + 1
    return [key for key, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:12]]


def signal_keywords(note: str) -> list[str]:
    candidates = query_terms(note)
    cleaned: list[str] = []
    blocked = {
        "这个",
        "那个",
        "可以",
        "作为",
        "有关",
        "不错",
        "觉得",
        "里面",
        "后续",
        "参考",
        "and",
        "the",
        "for",
        "with",
        "from",
        "into",
        "that",
        "this",
    }
    for candidate in sorted(candidates, key=lambda value: (-len(value), value)):
        if candidate in blocked or len(candidate) < 2:
            continue
        if re.search(r"\d{4}-\d{2}-\d{2}-[a-f0-9]{8}", candidate, flags=re.I):
            continue
        if candidate.startswith(("evt-", "blobs/", "items/", "source.json", "note.md")):
            continue
        if re.fullmatch(r"[a-z0-9_-]+-\d{4}-\d{2}-\d{2}-[a-f0-9]{8}", candidate, flags=re.I):
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]{2,6}", candidate) or re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{2,}", candidate):
            normalized = candidate.lower()
            if normalized not in cleaned:
                cleaned.append(normalized)
    return cleaned[:60]


def primary_content_text(raw_text: str) -> str:
    frame_ocr_match = re.search(r"(?:^|\n)Frame OCR:\n(?P<body>.*)\Z", raw_text, flags=re.S)
    frame_ocr_text = frame_ocr_match.group("body").strip() if frame_ocr_match else ""
    asr_match = re.search(r"(?:^|\n)ASR Transcript:\n(?P<body>.*?)(?:\n\nFrame OCR:|\Z)", raw_text, flags=re.S)
    asr_text = asr_match.group("body").strip() if asr_match else ""
    youtube_match = re.search(r"(?:^|\n)YouTube Transcript:\n(?P<body>.*?)(?:\n\nASR Transcript:|\n\nFrame OCR:|\Z)", raw_text, flags=re.S)
    youtube_text = youtube_match.group("body").strip() if youtube_match else ""
    description_match = re.search(
        r"(?:^|\n)Description:\n(?P<body>.*?)(?:\n\n(?:Download URLs:|Subtitle tracks:|YouTube Transcript:|ASR Transcript:|Frame OCR:|[A-Za-z][A-Za-z ]+ endpoint:)|\Z)",
        raw_text,
        flags=re.S,
    )
    if description_match:
        body = description_match.group("body").strip()
        if body and body.lower() != "pending":
            if youtube_text:
                body += "\n\nYouTube Transcript:\n" + youtube_text
            if asr_text:
                body += "\n\nASR Transcript:\n" + asr_text
            if frame_ocr_text:
                body += "\n\nFrame OCR:\n" + frame_ocr_text
            return body.strip()
    if youtube_text:
        if frame_ocr_text:
            youtube_text += "\n\nFrame OCR:\n" + frame_ocr_text
        return youtube_text
    if asr_text:
        if frame_ocr_text:
            asr_text += "\n\nFrame OCR:\n" + frame_ocr_text
        return asr_text
    if frame_ocr_text:
        return frame_ocr_text
    return raw_text


def local_analysis(library: Path, item_id: str) -> dict[str, Any]:
    events = load_events(library)
    item_events = events_for_item(events, item_id)
    payload = latest_capture_payload(item_events)
    capture = latest_event(item_events, "capture")
    if not payload or not capture:
        raise SystemExit(f"Cannot analyze failed or missing capture: {item_id}")
    raw_text = read_blob_text(library, str(payload.get("raw_text_path") or ""))
    if not raw_text.strip():
        raise SystemExit(f"No raw text available for analysis: {item_id}")
    analysis_text = primary_content_text(raw_text)
    signals = collect_user_signals(item_events)
    user_notes = [signal["note"] for signal in signals if signal.get("note")]
    sentences = clean_sentences(analysis_text)
    if len(sentences) >= 2 and len(sentences[0]) < 100:
        summary = " ".join(sentences[:2])[:280].strip()
    else:
        summary = sentences[0] if sentences else analysis_text[:180].strip()
    paragraphs = [part.strip() for part in re.split(r"\n{2,}", analysis_text) if len(part.strip()) > 30]
    structure = [paragraph[:180] for paragraph in paragraphs[:5]] or [summary]
    tags = keyword_candidates(analysis_text, user_notes)[:8]
    key_units = [sentence[:220] for sentence in sentences[:8]] or [summary]
    reusable = []
    if user_notes:
        reusable.append("User-provided signal: " + " / ".join(user_notes[:3]))
    reusable.extend(key_units[:4])
    candidate_use_cases = [
        "May fit research/reference work because it contains extractable claims, examples, or source context.",
        "May fit writing/planning work only where the evidence excerpt directly supports the task.",
    ]
    if any("视频" in note or "idea" in note.lower() or "审美" in note for note in user_notes):
        candidate_use_cases.append("May fit content/video ideation because the user signal mentions idea, video, or aesthetics.")
    if any("活动" in note or "策划" in note for note in user_notes):
        candidate_use_cases.append("May fit activity planning because the user signal explicitly mentions planning details.")
    cautions = [
        "Verify time-sensitive claims before reuse.",
        "Treat platform/social content as a signal until corroborated by stronger sources.",
        "Do not cite inferred use cases as source facts.",
    ]
    if len(raw_text.strip()) < 80:
        cautions.append("Captured evidence is very thin and may only be a landing page, login page, or platform shell.")
    if payload.get("access_challenge"):
        cautions.append(f"Captured page appears to be an access challenge ({payload.get('access_challenge')}); do not treat it as source content.")
    if "ASR Transcript:" in raw_text:
        cautions.append("ASR transcript may contain recognition errors; check the source video before quoting exact wording.")
    if payload.get("content_type") == "video" and payload.get("visual_frame_status") != "saved":
        cautions.append("No saved visual frames are available yet; do not treat this as complete video-scene understanding.")
    return {
        "summary": summary,
        "structure": structure,
        "key_units": key_units,
        "reusable_material": reusable[:8],
        "candidate_use_cases": candidate_use_cases,
        "cautions": cautions,
        "tags": tags,
        "agent_inference": [
            {
                "claim": "Local heuristic analysis extracted candidate tags, summary, and use cases.",
                "confidence": 0.35,
                "evidence_event_ids": [event.get("event_id") for event in item_events if event.get("type") == "capture"],
            }
        ],
        "analysis_method": "local_heuristic_no_llm",
    }


def load_item_evidence_index(library: Path, item_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    source = load_projected_source(library, item_id)
    if not source:
        raise ValueError(f"No projected source for item: {item_id}")
    facts = source.get("content_facts") or {}
    evidence_path = library / str(facts.get("evidence_index_path") or "")
    if not evidence_path.exists():
        project_item(library, item_id)
        source = load_projected_source(library, item_id)
        facts = source.get("content_facts") or {}
        evidence_path = library / str(facts.get("evidence_index_path") or "")
    if not evidence_path.exists():
        raise ValueError(f"No evidence index for item: {item_id}")
    evidence_index = json.loads(evidence_path.read_text(encoding="utf-8"))
    return source, evidence_index


def prepare_analysis_request(library: Path, item_id: str, *, role: str) -> dict[str, Any]:
    source, evidence_index = load_item_evidence_index(library, item_id)
    selected = evidence_for_role(evidence_index, role)
    config = load_model_config(library)
    semantic_vision = capability_profile_allows_semantic_vision(config)
    if role == "vision" and not semantic_vision:
        raise ValueError("The selected capability profile does not allow semantic vision analysis.")
    if role == "review" and not semantic_vision:
        selected = [
            entry
            for entry in selected
            if entry.get("kind") in {"source_text", "transcript_segment", "frame_ocr", "image_ocr"}
        ]
    request_dir = library / "queues" / "analysis" / item_id
    request_dir.mkdir(parents=True, exist_ok=True)
    request_path = request_dir / f"{role}-request.json"
    facts = source.get("content_facts") or {}
    request = {
        "schema_version": 1,
        "item_id": item_id,
        "role": role,
        "capability_profile": capability_profile_name(config),
        "title": facts.get("title") or item_id,
        "platform": facts.get("platform") or "unknown",
        "content_type": facts.get("content_type") or "unknown",
        "source_url": facts.get("source_url") or facts.get("canonical_url") or "",
        "user_signal": source.get("user_signal") or [],
        "evidence": selected,
        "output_contract": profile_analysis_contract(role, config),
        "rules": [
            "Use only the supplied evidence.",
            "Attach evidence_ids to every factual summary or claim.",
            "Keep content facts separate from user signals and candidate use cases.",
            "Return one JSON object and no surrounding prose.",
        ],
        "request_path": relpath(request_path, library),
    }
    if role == "review":
        request["existing_analysis"] = source.get("analysis") or {}
        request["rules"].extend(
            [
                "Review the existing text/vision analysis against the supplied source evidence; correct unsupported claims instead of merely restating them.",
                "Return only the corrected reader-facing note content. Do not put review status, audit commentary, validation results, or phrases such as 'review passed' into summary, structure, key units, reusable material, use cases, cautions, or tags.",
                "Do not add process tags such as review-passed or reviewed.",
            ]
        )
        if not semantic_vision:
            request["rules"].append(
                "This OCR-only profile must not make semantic visual claims, produce a visual summary, timeline, or page analysis, or mark vision complete."
            )
    request_path.write_text(json.dumps(request, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    item_events = events_for_item(load_events(library), item_id)
    capture = latest_event(item_events, "capture") or latest_event(item_events, "capture_failed") or {}
    append_event(
        library,
        "analysis_requested",
        item_id,
        str(capture.get("source_url") or ""),
        str(capture.get("url_hash") or ""),
        {"role": role, "request_path": relpath(request_path, library), "evidence_count": len(selected)},
    )
    return request


def _safe_model_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    allowed = {"profile", "provider", "runtime", "model", "usage", "latency_ms", "prompt_version", "response_id", "chunk_count"}
    return {key: value for key, value in metadata.items() if key in allowed}


def _analysis_sensitive_content(analysis: dict[str, Any], library: Path) -> bool:
    serialized = json.dumps(analysis, ensure_ascii=False, sort_keys=True)
    if re.search(r"\bsk-[A-Za-z0-9_-]{12,}\b", serialized) or re.search(r"Bearer\s+\S+", serialized, flags=re.I):
        return True
    sensitive_keys = {"api_key", "apikey", "access_token", "authorization", "password", "secret", "cookie"}

    def has_sensitive_key(value: Any) -> bool:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
                if normalized in sensitive_keys or has_sensitive_key(child):
                    return True
        elif isinstance(value, list):
            return any(has_sensitive_key(child) for child in value)
        return False

    if has_sensitive_key(analysis):
        return True
    config = load_model_config(library)
    for profile in (config.get("profiles") or {}).values():
        secret = resolve_model_api_key(library, profile)
        if len(secret) >= 8 and secret in serialized:
            return True
    return False


def merge_model_usage(results: list[dict[str, Any]]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for result in results:
        for key, value in (result.get("usage") or {}).items():
            if isinstance(value, int):
                merged[key] = merged.get(key, 0) + value
    return merged


def commit_analysis_payload(
    library: Path,
    item_id: str,
    *,
    role: str,
    analysis: dict[str, Any],
    model_metadata: dict[str, Any],
) -> dict[str, Any]:
    config = load_model_config(library)
    if role == "vision" and not capability_profile_allows_semantic_vision(config):
        return {
            "status": "failed",
            "error_code": "semantic_vision_unsupported",
            "errors": ["The selected capability profile does not allow semantic vision analysis."],
        }
    if _analysis_sensitive_content(analysis, library):
        return {
            "status": "failed",
            "error_code": "sensitive_content_detected",
            "errors": ["analysis payload contains credential-like content"],
        }
    _, evidence_index = load_item_evidence_index(library, item_id)
    validation = validate_analysis_payload(
        analysis,
        evidence_index,
        role=role,
        allow_semantic_vision=capability_profile_allows_semantic_vision(config),
    )
    if not validation.get("valid"):
        errors = validation.get("errors") or []
        if any(str(error).startswith("review process narration") for error in errors):
            error_code = "review_process_narration"
        elif any(str(error).startswith("unknown evidence reference") for error in errors):
            error_code = "invalid_evidence_reference"
        else:
            error_code = "invalid_analysis_schema"
        return {
            "status": "failed",
            "error_code": error_code,
            "errors": errors,
        }
    item_events = events_for_item(load_events(library), item_id)
    capture = latest_event(item_events, "capture") or latest_event(item_events, "capture_failed") or {}
    metadata = _safe_model_metadata(model_metadata)
    metadata["result_hash"] = sha256_text(json.dumps(analysis, ensure_ascii=False, sort_keys=True), 16)
    append_event(
        library,
        "analysis_completed",
        item_id,
        str(capture.get("source_url") or ""),
        str(capture.get("url_hash") or ""),
        {
            "role": role,
            "analysis": analysis,
            "model": metadata,
            "analysis_schema_version": 1,
            "evidence_references": validation.get("evidence_references") or [],
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    projected = load_projected_source(library, item_id)
    return {
        "status": "completed",
        "item_analysis_status": projected.get("analysis_status") or "pending",
        "missing_roles": projected.get("analysis_missing_roles") or [],
        "item_id": item_id,
        "role": role,
        "note_path": str(note_path),
        "model": metadata,
    }


def model_status_snapshot(library: Path) -> dict[str, Any]:
    config = load_model_config(library)
    routes = resolve_model_routes(config)
    profiles: dict[str, Any] = {}
    for name, profile in (config.get("profiles") or {}).items():
        runtime = str(profile.get("runtime") or "")
        key_ready = True if runtime in {"host-agent", "capture-only"} else bool(resolve_model_api_key(library, profile))
        profiles[name] = {
            "runtime": runtime,
            "preset": profile.get("preset") or "custom",
            "base_url": profile.get("base_url") or "",
            "model": profile.get("model") or "",
            "capabilities": profile.get("capabilities") or [],
            "max_input_chars": int(profile.get("max_input_chars") or 60000),
            "credential_state": "ready" if key_ready else "missing",
        }
    return {
        "schema_version": 1,
        "distribution": str(config.get("distribution") or capability_profile(config).get("distribution") or DEFAULT_DISTRIBUTION),
        "capability_profile": capability_profile_name(config),
        "profiles": profiles,
        "routes": config.get("routes") or {},
        "resolved_routes": routes.get("resolved") or {},
        "missing_capabilities": routes.get("missing_capabilities") or [],
        "remote_content_allowed": bool(config.get("remote_content_allowed")),
    }


def model_doctor_snapshot(library: Path, profile_name: str, *, live: bool) -> dict[str, Any]:
    config = load_model_config(library)
    profile = (config.get("profiles") or {}).get(profile_name)
    if not profile:
        return {"status": "blocked", "error_code": "profile_not_found", "profile": profile_name}
    runtime = str(profile.get("runtime") or "")
    if runtime == "host-agent":
        return {"status": "ready", "profile": profile_name, "runtime": runtime, "checks": {"host_agent": "available_when_skill_is_running"}}
    if runtime == "capture-only":
        return {"status": "ready", "profile": profile_name, "runtime": runtime, "checks": {"analysis": "disabled"}}
    api_key = resolve_model_api_key(library, profile)
    if not api_key:
        return {"status": "blocked", "error_code": "credential_missing", "profile": profile_name, "runtime": runtime}
    if not live:
        return {"status": "configured", "profile": profile_name, "runtime": runtime, "checks": {"credential": "present", "live": "not_run"}}
    text_result = call_openai_compatible(
        profile,
        api_key,
        [
            {"role": "system", "content": "Return one JSON object only."},
            {"role": "user", "content": 'Return {"ok": true, "capability": "text"}.'},
        ],
        timeout=30,
    )
    checks: dict[str, Any] = {"text": text_result.get("status"), "text_error_code": text_result.get("error_code", "")}
    status = "ready" if text_result.get("status") == "completed" else "blocked"
    doctor_results = [text_result]
    if status == "ready":
        context_chars = max(256, int(profile.get("max_input_chars") or 60000))
        context_result = call_openai_compatible(
            profile,
            api_key,
            [
                {"role": "system", "content": "Return one JSON object only."},
                {
                    "role": "user",
                    "content": ("x" * context_chars) + '\nReturn {"ok": true, "capability": "context"}.',
                },
            ],
            timeout=90,
        )
        doctor_results.append(context_result)
        checks["context"] = context_result.get("status")
        checks["context_error_code"] = context_result.get("error_code", "")
        checks["context_probe_chars"] = context_chars
        if context_result.get("status") != "completed":
            status = "partial"
    if "vision" in set(profile.get("capabilities") or []) and text_result.get("status") == "completed":
        pixel = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        vision_result = call_openai_compatible(
            profile,
            api_key,
            [
                {"role": "system", "content": "Return one JSON object only."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": 'Inspect this image and return {"ok": true, "capability": "vision"}.'},
                        {"type": "image_url", "image_url": {"url": pixel}},
                    ],
                },
            ],
            timeout=30,
        )
        checks["vision"] = vision_result.get("status")
        checks["vision_error_code"] = vision_result.get("error_code", "")
        if vision_result.get("status") != "completed":
            status = "partial"
        doctor_results.append(vision_result)
    return {
        "status": status,
        "profile": profile_name,
        "runtime": runtime,
        "model": profile.get("model") or "",
        "checks": checks,
        "usage": merge_model_usage(doctor_results),
        "latency_ms": sum(int(result.get("latency_ms") or 0) for result in doctor_results),
    }


def _compact_synthesis_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: compacted
            for key, child in value.items()
            if key != "claim_evidence_ids"
            if (compacted := _compact_synthesis_value(child)) not in (None, "", [], {})
        }
    if isinstance(value, list):
        return [compacted for child in value if (compacted := _compact_synthesis_value(child)) not in (None, "", [], {})]
    return value


def _synthesis_payload_text(item_id: str, role: str, outputs: list[dict[str, Any]], level: int) -> str:
    payload = {
        "item_id": item_id,
        "role": role,
        "synthesis_level": level,
        "chunk_outputs": [_compact_synthesis_value(output) for output in outputs],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _map_synthesis_evidence_ids(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, dict):
        mapped: dict[str, Any] = {}
        for key, child in value.items():
            if key == "claim_evidence_ids" and isinstance(child, dict):
                mapped[key] = {
                    field: [
                        [mapping.get(str(reference), str(reference)) for reference in references]
                        if isinstance(references, list)
                        else references
                        for references in reference_lists
                    ]
                    if isinstance(reference_lists, list)
                    else reference_lists
                    for field, reference_lists in child.items()
                }
            elif key.endswith("evidence_ids") and isinstance(child, list):
                mapped[key] = [mapping.get(str(reference), str(reference)) for reference in child]
            else:
                mapped[key] = _map_synthesis_evidence_ids(child, mapping)
        return mapped
    if isinstance(value, list):
        return [_map_synthesis_evidence_ids(child, mapping) for child in value]
    return value


def _synthesis_reference_ids(value: Any) -> list[str]:
    references: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "claim_evidence_ids" and isinstance(child, dict):
                for reference_lists in child.values():
                    if not isinstance(reference_lists, list):
                        continue
                    for evidence_refs in reference_lists:
                        if isinstance(evidence_refs, list):
                            references.extend(str(reference) for reference in evidence_refs if reference)
            elif key.endswith("evidence_ids") and isinstance(child, list):
                references.extend(str(reference) for reference in child if reference)
            else:
                references.extend(_synthesis_reference_ids(child))
    elif isinstance(value, list):
        for child in value:
            references.extend(_synthesis_reference_ids(child))
    return references


def synthesize_analysis_outputs(
    profile: dict[str, Any],
    api_key: str,
    *,
    item_id: str,
    role: str,
    outputs: list[dict[str, Any]],
    output_contract: dict[str, Any],
    max_chars: int,
    model_results: list[dict[str, Any]],
) -> dict[str, Any]:
    evidence_ids = list(dict.fromkeys(reference for output in outputs for reference in _synthesis_reference_ids(output)))
    aliases = {reference: f"e{index}" for index, reference in enumerate(evidence_ids, start=1)}
    reverse_aliases = {alias: reference for reference, alias in aliases.items()}
    current = [_map_synthesis_evidence_ids(dict(output), aliases) for output in outputs]
    max_chars = max(256, int(max_chars))
    for level in range(1, 33):
        if len(current) == 1:
            return {
                "status": "completed",
                "output": _map_synthesis_evidence_ids(current[0], reverse_aliases),
                "synthesis_levels": level - 1,
            }
        batches: list[list[dict[str, Any]]] = []
        batch: list[dict[str, Any]] = []
        for output in current:
            if len(_synthesis_payload_text(item_id, role, [output], level)) > max_chars:
                return {
                    "status": "failed",
                    "error_code": "model_synthesis_output_too_large",
                    "error": "A single model window output exceeds the configured synthesis context limit.",
                }
            if batch and len(_synthesis_payload_text(item_id, role, batch + [output], level)) > max_chars:
                batches.append(batch)
                batch = []
            batch.append(output)
        if batch:
            batches.append(batch)

        previous_size = sum(len(json.dumps(_compact_synthesis_value(output), ensure_ascii=False, separators=(",", ":"))) for output in current)
        next_outputs: list[dict[str, Any]] = []
        for batch_index, values in enumerate(batches, start=1):
            user_content = _synthesis_payload_text(item_id, role, values, level)
            result = call_openai_compatible(
                profile,
                api_key,
                [
                    {
                        "role": "system",
                        "content": (
                            "Merge every supplied analysis window into one concise evidence-grounded JSON object. "
                            "Preserve valid evidence IDs, omit no input window, and follow this contract: "
                            + json.dumps(output_contract, ensure_ascii=False, separators=(",", ":"))
                        ),
                    },
                    {"role": "user", "content": user_content},
                ],
            )
            model_results.append(result)
            if result.get("status") != "completed":
                return {**result, "synthesis_level": level, "synthesis_batch": batch_index}
            next_outputs.append(dict(result.get("output") or {}))
        next_size = sum(len(json.dumps(_compact_synthesis_value(output), ensure_ascii=False, separators=(",", ":"))) for output in next_outputs)
        if len(next_outputs) >= len(current) and next_size >= previous_size:
            return {
                "status": "failed",
                "error_code": "model_synthesis_no_progress",
                "error": "Hierarchical synthesis could not reduce outputs within the configured context limit.",
            }
        current = next_outputs
    return {
        "status": "failed",
        "error_code": "model_synthesis_too_many_levels",
        "error": "Hierarchical synthesis exceeded the maximum number of reduction levels.",
    }


def run_model_analysis(library: Path, item_id: str, *, role: str, profile_name: str = "") -> dict[str, Any]:
    config = load_model_config(library)
    role_key = {"text": "text_analysis", "vision": "vision_analysis", "review": "final_review"}[role]
    selected_name = profile_name or str((config.get("routes") or {}).get(role_key) or "")
    profile = (config.get("profiles") or {}).get(selected_name)
    if not profile:
        return {"status": "pending", "error_code": "model_route_missing", "role": role}
    runtime = str(profile.get("runtime") or "")
    request = prepare_analysis_request(library, item_id, role=role)
    if runtime == "host-agent":
        return {"status": "pending_host_agent", "role": role, "profile": selected_name, "request_path": request["request_path"]}
    if runtime == "capture-only":
        return {"status": "pending", "role": role, "profile": selected_name, "error_code": "capture_only"}
    if not config.get("remote_content_allowed"):
        return {"status": "pending", "role": role, "profile": selected_name, "error_code": "remote_content_not_allowed"}
    api_key = resolve_model_api_key(library, profile)
    if not api_key:
        return {"status": "pending", "role": role, "profile": selected_name, "error_code": "credential_missing"}
    max_input_chars = int(profile.get("max_input_chars") or 60000)
    remote_request = dict(request)
    existing_analysis = remote_request.pop("existing_analysis", None)
    if isinstance(existing_analysis, dict) and existing_analysis:
        remote_request["evidence"] = list(remote_request.get("evidence") or []) + [
            {
                "evidence_id": "analysis-draft-context",
                "kind": "analysis_draft",
                "text": json.dumps(existing_analysis, ensure_ascii=False, separators=(",", ":")),
                "instruction": "Review this draft but do not cite this context ID as source evidence.",
            }
        ]
    try:
        chunks = chunk_analysis_request(remote_request, max_chars=max_input_chars)
    except ValueError as exc:
        return {"status": "failed", "error_code": "analysis_chunking_failed", "error": str(exc), "role": role, "profile": selected_name}
    model_results: list[dict[str, Any]] = []
    chunk_outputs: list[dict[str, Any]] = []
    for chunk in chunks:
        result = call_openai_compatible(
            profile,
            api_key,
            [
                {
                    "role": "system",
                    "content": (
                        "You are an evidence-grounded content analyst. Analyze this complete evidence window, use only source evidence IDs for claims, "
                        "and return one JSON object. Contract: "
                        + json.dumps(request.get("output_contract") or {}, ensure_ascii=False, separators=(",", ":"))
                        + " Rules: "
                        + " ".join(str(rule) for rule in (request.get("rules") or []))
                    ),
                },
                {"role": "user", "content": json.dumps(chunk, ensure_ascii=False, separators=(",", ":"))},
            ],
        )
        model_results.append(result)
        if result.get("status") != "completed":
            append_event(
                library,
                "analysis_failed",
                item_id,
                str(request.get("source_url") or ""),
                "",
                {
                    "role": role,
                    "profile": selected_name,
                    "runtime": runtime,
                    "chunk_index": chunk.get("chunk_index"),
                    "chunk_count": len(chunks),
                    "error_code": result.get("error_code") or "model_failed",
                    "error": result.get("error") or "",
                },
            )
            return {**result, "role": role, "profile": selected_name, "chunk_index": chunk.get("chunk_index"), "chunk_count": len(chunks)}
        chunk_outputs.append(dict(result.get("output") or {}))

    if len(chunk_outputs) > 1:
        result = synthesize_analysis_outputs(
            profile,
            api_key,
            item_id=item_id,
            role=role,
            outputs=chunk_outputs,
            output_contract=dict(request.get("output_contract") or {}),
            max_chars=max_input_chars,
            model_results=model_results,
        )
        if result.get("status") != "completed":
            append_event(
                library,
                "analysis_failed",
                item_id,
                str(request.get("source_url") or ""),
                "",
                {
                    "role": role,
                    "profile": selected_name,
                    "runtime": runtime,
                    "chunk_count": len(chunks),
                    "error_code": result.get("error_code") or "model_synthesis_failed",
                    "error": result.get("error") or "",
                },
            )
            return {**result, "role": role, "profile": selected_name, "chunk_count": len(chunks)}
    else:
        result = model_results[0]
    return commit_analysis_payload(
        library,
        item_id,
        role=role,
        analysis=result["output"],
        model_metadata={
            "profile": selected_name,
            "provider": profile.get("preset") or "custom",
            "runtime": runtime,
            "model": result.get("model") or profile.get("model") or "",
            "usage": merge_model_usage(model_results),
            "latency_ms": sum(int(value.get("latency_ms") or 0) for value in model_results),
            "response_id": result.get("response_id") or "",
            "prompt_version": 1,
            "chunk_count": len(chunks),
        },
    )


def run_configured_analysis_pipeline(
    library: Path,
    item_id: str,
    facts: dict[str, Any],
    *,
    text_profile_name: str = "",
) -> list[dict[str, Any]]:
    """Run prerequisite roles, then queue or run final review only after they complete."""
    results = [run_model_analysis(library, item_id, role="text", profile_name=text_profile_name)]
    config = load_model_config(library)
    required_roles = required_analysis_roles(facts, config)
    if "vision" in required_roles:
        results.append(run_model_analysis(library, item_id, role="vision"))

    prerequisites_complete = all(result.get("status") == "completed" for result in results)
    resolved_routes = (resolve_model_routes(config).get("resolved") or {})
    if prerequisites_complete and resolved_routes.get("final_review"):
        results.append(run_model_analysis(library, item_id, role="review"))
    return results


def rebuild_all_projections(library: Path) -> None:
    events = load_events(library)
    item_ids = sorted({str(event.get("item_id")) for event in events if event.get("item_id")})
    for item_id in item_ids:
        project_item(library, item_id)
    rebuild_index(library)


def iter_projected_sources(library: Path) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for source_path in sorted((library / "items").glob("**/source.json")):
        try:
            source = json.loads(source_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        source["_path"] = relpath(source_path, library)
        note_path = source_path.with_name("note.md")
        source["_note_path"] = relpath(note_path, library) if note_path.exists() else ""
        source["_note_text"] = note_path.read_text(encoding="utf-8") if note_path.exists() else ""
        sources.append(source)
    return sources


def rebuild_index(library: Path) -> None:
    ensure_library(library)
    sources = iter_projected_sources(library)
    documents: list[dict[str, Any]] = []
    for source in sources:
        facts = source.get("content_facts") or {}
        analysis = source.get("analysis") or {}
        signals = source.get("user_signal") or []
        documents.append(
            {
                "item_id": source.get("item_id", ""),
                "title": facts.get("title", ""),
                "platform": facts.get("platform", ""),
                "tags": " ".join(analysis.get("tags") or []),
                "user_notes": " ".join(str(signal.get("note", "")) for signal in signals),
                "summary": analysis.get("summary", ""),
                "body": source.get("_note_text", ""),
                "note_path": source.get("_note_path", ""),
            }
        )
    db_path = library / "index.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS documents (item_id TEXT PRIMARY KEY, title TEXT, platform TEXT, tags TEXT, user_notes TEXT, summary TEXT, body TEXT, note_path TEXT)"
        )
        conn.execute("DELETE FROM documents")
        conn.execute("DROP TABLE IF EXISTS documents_fts")
        fts_ready = False
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE documents_fts USING fts5(item_id UNINDEXED, title, platform, tags, user_notes, summary, body, note_path UNINDEXED, tokenize='trigram')"
            )
            fts_ready = True
        except sqlite3.OperationalError:
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE documents_fts USING fts5(item_id UNINDEXED, title, platform, tags, user_notes, summary, body, note_path UNINDEXED, tokenize='unicode61')"
                )
                fts_ready = True
            except sqlite3.OperationalError:
                fts_ready = False
        for document in documents:
            values = tuple(
                document[key]
                for key in ("item_id", "title", "platform", "tags", "user_notes", "summary", "body", "note_path")
            )
            conn.execute(
                "INSERT OR REPLACE INTO documents VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
            if fts_ready:
                conn.execute("INSERT INTO documents_fts VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)
        conn.commit()
    finally:
        conn.close()
    (library / "index.jsonl").write_text(
        "".join(json.dumps(document, ensure_ascii=False, sort_keys=True) + "\n" for document in documents),
        encoding="utf-8",
    )


def query_terms(query: str) -> list[str]:
    raw_terms = [term.lower() for term in re.split(r"\s+", query.strip()) if term.strip()]
    terms: set[str] = set(raw_terms)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", query):
        if len(chunk) <= 6:
            terms.add(chunk)
        for size in range(2, min(6, len(chunk)) + 1):
            for index in range(0, len(chunk) - size + 1):
                terms.add(chunk[index : index + size])
    latin = re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,}", query)
    terms.update(term.lower() for term in latin)
    return sorted(term for term in terms if term)


def score_document(query: str, doc: dict[str, Any]) -> int:
    terms = query_terms(query)
    if not terms:
        terms = [query.lower()]
    fields = {
        "title": 6,
        "user_notes": 5,
        "tags": 4,
        "summary": 3,
        "body": 1,
        "platform": 1,
    }
    score = 0
    for field, weight in fields.items():
        value = str(doc.get(field) or "").lower()
        for term in terms:
            if term and term in value:
                score += weight
    return score


def search_library(library: Path, query: str, limit: int) -> list[dict[str, Any]]:
    rebuild_index(library)
    conn = sqlite3.connect(library / "index.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        docs: list[dict[str, Any]] = []
        match_terms = [term for term in re.split(r"\s+", query.strip()) if len(term) >= 3]
        if match_terms:
            match_query = " OR ".join('"' + term.replace('"', '""') + '"' for term in match_terms)
            try:
                docs = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT d.*, bm25(documents_fts, 0, 8, 1, 5, 7, 4, 2, 0) AS fts_rank "
                        "FROM documents_fts JOIN documents d ON d.item_id = documents_fts.item_id "
                        "WHERE documents_fts MATCH ?",
                        (match_query,),
                    )
                ]
            except sqlite3.OperationalError:
                docs = []
        if not docs:
            docs = [dict(row) for row in conn.execute("SELECT * FROM documents")]
    finally:
        conn.close()
    ranked = []
    for doc in docs:
        score = score_document(query, doc)
        if score > 0:
            doc["score"] = score
            ranked.append(doc)
    return sorted(
        ranked,
        key=lambda item: (-item["score"], float(item.get("fts_rank") or 0.0), item.get("title", "")),
    )[:limit]


def render_search_results(query: str, results: list[dict[str, Any]]) -> str:
    lines = [f"# Search Results: {query}", ""]
    if not results:
        lines.append("No local materials matched this query.")
        return "\n".join(lines)
    for index, result in enumerate(results, start=1):
        lines.extend(
            [
                f"## {index}. {result.get('title') or result.get('item_id')}",
                "",
                f"- Item: `{result.get('item_id')}`",
                f"- Platform: {result.get('platform') or 'unknown'}",
                f"- Score: {result.get('score')}",
                f"- Note: `{result.get('note_path')}`",
                f"- Summary: {result.get('summary') or 'pending'}",
                "",
            ]
        )
    return "\n".join(lines)


def render_reuse(task: str, results: list[dict[str, Any]]) -> str:
    lines = [f"# Reuse Brief: {task}", ""]
    if not results:
        lines.extend(
            [
                "No strong local matches were found.",
                "",
                "## Next Step",
                "",
                "- Add or capture more source material before relying on this library for the task.",
            ]
        )
        return "\n".join(lines)
    lines.extend(["## Strong / Useful Local Materials", ""])
    for result in results:
        lines.extend(
            [
                f"### {result.get('title') or result.get('item_id')}",
                "",
                f"- Item: `{result.get('item_id')}`",
                f"- Why it may help: matched the task through local title, tags, user notes, summary, or body evidence.",
                f"- Reusable point: {result.get('summary') or 'Open the note and inspect pending analysis.'}",
                "- Risk: verify time-sensitive claims and avoid treating inferred use cases as source facts.",
                f"- Note: `{result.get('note_path')}`",
                "",
            ]
        )
    lines.extend(
        [
            "## Gaps",
            "",
            "- Check whether the selected materials contain enough direct evidence for the task.",
            "- Run external research after local reuse when the library does not cover current facts, prices, releases, or policies.",
        ]
    )
    return "\n".join(lines)


def preference_terms_from_events(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    terms: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event.get("payload") or {}
        item_id = event.get("item_id", "")
        values: list[str] = []
        if event.get("type") in {"capture", "user_signal_added"}:
            note = payload.get("user_note") or payload.get("note") or ""
            if note not in INTERNAL_SIGNAL_NOTES:
                values.extend(signal_keywords(note))
        if event.get("type") == "analysis_completed":
            for tag in payload.get("tags") or []:
                if str(tag) not in INTERNAL_SIGNAL_NOTES:
                    values.extend(signal_keywords(str(tag))[:1])
        for value in values:
            key = str(value).strip().lower()
            if not key:
                continue
            entry = terms.setdefault(key, {"count": 0, "items": set(), "events": []})
            entry["count"] += 1
            if item_id:
                entry["items"].add(item_id)
            entry["events"].append(event.get("event_id"))
    return terms


def rejected_preferences(events: list[dict[str, Any]]) -> dict[str, str]:
    rejected: dict[str, str] = {}
    for event in events:
        if event.get("type") != "preference_rejected":
            continue
        payload = event.get("payload") or {}
        pref_id = str(payload.get("preference_id") or "")
        if pref_id:
            rejected[pref_id] = str(payload.get("reason") or "")
    return rejected


def preference_id(term: str) -> str:
    return f"pref-{sha256_text(term, 10)}"


def build_preferences(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    terms = preference_terms_from_events(events)
    rejected = rejected_preferences(events)
    preferences: list[dict[str, Any]] = []
    for term, data in terms.items():
        count = int(data["count"])
        if count < 2:
            continue
        pref_id = preference_id(term)
        status = "stable" if count >= 6 else "active" if count >= 3 else "emerging"
        if pref_id in rejected:
            status = "rejected"
        preferences.append(
            {
                "preference_id": pref_id,
                "term": term,
                "status": status,
                "count": count,
                "confidence": min(0.85, 0.25 + count * 0.1),
                "evidence_items": sorted(data["items"])[:8],
                "evidence_events": data["events"][:12],
                "rejection_reason": rejected.get(pref_id, ""),
                "wording": f"Based on {count} saved/reused records, `{term}` may be worth attention.",
            }
        )
    compact: list[dict[str, Any]] = []
    for pref in sorted(preferences, key=lambda item: (-len(item["term"]), -item["count"], item["term"])):
        term = pref["term"]
        if any(term in existing["term"] and existing["count"] >= pref["count"] - 1 for existing in compact):
            continue
        compact.append(pref)
    return compact


def write_interest_model(library: Path, preferences: list[dict[str, Any]]) -> Path:
    path = library / "profile" / "interest-model.md"
    lines = [
        "# Interest Model",
        "",
        f"Generated: {utc_now()}",
        "",
        "> This file is a projection from events.jsonl. Do not treat it as a hand-written profile.",
        "",
    ]
    if not preferences:
        lines.extend(["No repeated preference hypotheses yet.", ""])
    for pref in preferences:
        lines.extend(
            [
                f"## {pref['term']}",
                "",
                f"- Preference id: `{pref['preference_id']}`",
                f"- Status: {pref['status']}",
                f"- Confidence: {pref['confidence']:.2f}",
                f"- Safe wording: {pref['wording']}",
                f"- Evidence items: {', '.join('`' + item + '`' for item in pref['evidence_items']) or 'none'}",
                f"- Rejection reason: {pref['rejection_reason'] or 'none'}",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_library_readme(library: Path, sources: list[dict[str, Any]], preferences: list[dict[str, Any]]) -> Path:
    path = library / "README.md"
    platform_counts: dict[str, int] = {}
    for source in sources:
        platform = ((source.get("content_facts") or {}).get("platform") or "unknown")
        platform_counts[platform] = platform_counts.get(platform, 0) + 1
    lines = [
        "# Content Library",
        "",
        f"Generated: {utc_now()}",
        "",
        "This is a projection from `events/events.jsonl` and `blobs/`.",
        "",
        "## Current Map",
        "",
        f"- Items: {len(sources)}",
        f"- Active/repeated hypotheses: {len([pref for pref in preferences if pref['status'] != 'rejected'])}",
        "",
        "## Platforms",
        "",
    ]
    if platform_counts:
        lines.extend(f"- {platform}: {count}" for platform, count in sorted(platform_counts.items()))
    else:
        lines.append("- none")
    lines.extend(["", "## Recent Items", ""])
    for source in sources[-12:]:
        facts = source.get("content_facts") or {}
        lines.append(f"- `{source.get('item_id')}` {facts.get('title') or 'Untitled'}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_weekly_review(library: Path, preferences: list[dict[str, Any]], sources: list[dict[str, Any]]) -> Path:
    path = library / "weekly" / f"{week_id()}.md"
    lines = [
        f"# Weekly Content Review {week_id()}",
        "",
        f"Generated: {utc_now()}",
        "",
        "## New / Available Materials",
        "",
    ]
    if sources:
        for source in sources[-20:]:
            facts = source.get("content_facts") or {}
            lines.append(f"- `{source.get('item_id')}` {facts.get('title') or 'Untitled'} ({facts.get('platform') or 'unknown'})")
    else:
        lines.append("- none")
    lines.extend(["", "## Preference Hypotheses", ""])
    if preferences:
        for pref in preferences[:12]:
            lines.append(f"- `{pref['preference_id']}` {pref['wording']} Status: {pref['status']}.")
    else:
        lines.append("- No repeated hypotheses yet.")
    lines.extend(
        [
            "",
            "## Suggested Next Actions",
            "",
            "- Reuse strong local materials before starting external research.",
            "- Capture missing primary sources when a theme appears repeatedly but has weak evidence.",
            "- Reject stale or wrong hypotheses with `reject-preference` so future reviews stay honest.",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def resolve_library(value: str | None) -> Path:
    return Path(value).expanduser().resolve() if value else default_library_path().resolve()


def _print_json_or_summary(value: dict[str, Any], use_json: bool, summary: str) -> None:
    if use_json:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(summary)


def public_response(
    *,
    item_id: str = "",
    distribution: str = DEFAULT_DISTRIBUTION,
    capability_profile: str = DEFAULT_CAPABILITY_PROFILE,
    capture_status: str = "not_applicable",
    analysis_status: str = "not_applicable",
    verification_status: str = "not_verified",
    limitations: list[str] | None = None,
    model_route: str = "",
    missing_capabilities: list[str] | None = None,
    note_path: str = "",
    error_code: str = "",
    retry_action: str = "",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "request_id": event_id("request"),
        "item_id": item_id,
        "distribution": distribution,
        "capability_profile": capability_profile,
        "capture_status": capture_status,
        "analysis_status": analysis_status,
        "verification_status": verification_status,
        "limitations": list(limitations or []),
        "model_route": model_route,
        "missing_capabilities": list(missing_capabilities or []),
        "note_path": note_path,
        "error_code": error_code,
        "retry_action": retry_action,
        "details": details or {},
    }


def public_response_context(library: Path) -> dict[str, str]:
    config = load_model_config(library)
    profile = capability_profile(config)
    return {
        "distribution": str(config.get("distribution") or profile.get("distribution") or DEFAULT_DISTRIBUTION),
        "capability_profile": capability_profile_name(config),
    }


def command_configure_model(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    capabilities = parse_csv_values(args.capabilities, [])
    if not capabilities:
        defaults = {
            "deepseek": ["text", "structured_output", "translation"],
            "glm": ["text", "vision", "structured_output", "translation"],
            "custom": ["text", "structured_output"],
            "host-agent": ["text", "vision", "structured_output", "translation"],
            "capture-only": [],
        }
        capabilities = defaults[args.preset]
    routes = parse_csv_values(args.roles, [])
    profile = configure_model_profile(
        library,
        name=args.name,
        preset=args.preset,
        model=args.model,
        secret_source=args.secret_source,
        capabilities=capabilities,
        base_url=args.base_url,
        routes=routes,
        max_input_chars=args.max_input_chars,
    )
    if args.secret_source == "prompt":
        secret = getpass.getpass(f"API key for {args.name}: ").strip()
        if not secret:
            raise SystemExit("API key was empty; model profile was saved but credential remains missing.")
        secret_path = library / str(profile.get("api_key_file") or f".secrets/providers/{args.name}.key")
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_text(secret + "\n", encoding="utf-8")
        try:
            secret_path.chmod(0o600)
        except OSError:
            pass
    config = load_model_config(library)
    if args.allow_remote:
        config["remote_content_allowed"] = True
    write_model_config(library, config)
    snapshot = model_status_snapshot(library)
    value = {"status": "configured", "profile": args.name, "profile_config": snapshot["profiles"].get(args.name), "routes": snapshot["routes"]}
    response = public_response(
        **public_response_context(library),
        analysis_status="configured",
        model_route=args.name,
        missing_capabilities=snapshot.get("missing_capabilities") or [],
        details=value,
    )
    _print_json_or_summary(response, args.json, f"Configured model profile: {args.name}")


def command_model_status(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    snapshot = model_status_snapshot(library)
    lines = ["Model runtime status:"]
    for name, profile in snapshot["profiles"].items():
        lines.append(
            f"- {name}: runtime={profile['runtime']} model={profile['model'] or 'none'} credential={profile['credential_state']} capabilities={','.join(profile['capabilities'])}"
        )
    if snapshot["missing_capabilities"]:
        lines.append("Missing routes: " + ", ".join(snapshot["missing_capabilities"]))
    response = public_response(
        **public_response_context(library),
        analysis_status="configured",
        missing_capabilities=snapshot.get("missing_capabilities") or [],
        details=snapshot,
    )
    _print_json_or_summary(response, args.json, "\n".join(lines))


def command_model_doctor(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    snapshot = model_doctor_snapshot(library, args.profile, live=args.live)
    response = public_response(
        **public_response_context(library),
        analysis_status=str(snapshot.get("status") or "unknown"),
        model_route=args.profile,
        error_code=str(snapshot.get("error_code") or ""),
        details=snapshot,
    )
    _print_json_or_summary(response, args.json, f"Model doctor {args.profile}: {snapshot.get('status')}")
    if args.strict and snapshot.get("status") != "ready":
        raise SystemExit(1)


def command_prepare_analysis(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    request = prepare_analysis_request(library, args.item_id, role=args.role)
    route_key = {"text": "text_analysis", "vision": "vision_analysis", "review": "final_review"}[args.role]
    route = str((load_model_config(library).get("routes") or {}).get(route_key) or "")
    response = public_response(
        **public_response_context(library),
        item_id=args.item_id,
        capture_status="captured",
        analysis_status="prepared",
        model_route=route,
        details=request,
    )
    _print_json_or_summary(response, args.json, f"Analysis request: {library / request['request_path']}")


def command_commit_analysis(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    result_path = Path(args.file).expanduser().resolve()
    if not result_path.exists():
        raise SystemExit(f"Analysis result file not found: {result_path}")
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    metadata = payload.pop("_model", {}) if isinstance(payload, dict) else {}
    result = commit_analysis_payload(library, args.item_id, role=args.role, analysis=payload, model_metadata=metadata)
    response = public_response(
        **public_response_context(library),
        item_id=args.item_id,
        capture_status="captured",
        analysis_status=str(result.get("item_analysis_status") or result.get("status") or "unknown"),
        model_route=str((result.get("model") or {}).get("profile") or ""),
        missing_capabilities=[str(role) for role in (result.get("missing_roles") or [])],
        note_path=str(result.get("note_path") or ""),
        error_code=str(result.get("error_code") or ""),
        details=result,
    )
    _print_json_or_summary(response, args.json, f"Analysis {result.get('status')}: {args.item_id}")
    if result.get("status") != "completed":
        raise SystemExit(1)


def command_verify_item(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    item_id = resolve_case_item_id(library, args.target)
    source = load_projected_source(library, item_id) if item_id else {}
    result = {
        "item_id": item_id,
        **evaluate_capture_source(source, library=library, strict=bool(args.strict)),
    }
    response = public_response(
        **public_response_context(library),
        item_id=item_id or "",
        capture_status=str(result.get("verdict") or "unknown"),
        analysis_status=str(source.get("analysis_status") or "pending") if source else "pending",
        verification_status=str(result.get("verification_status") or "not_verified"),
        limitations=[str(value) for value in (result.get("limitations") or []) if value],
        note_path=str(next(iter((library / "items").glob(f"**/{item_id}/note.md")), "")) if item_id else "",
        error_code="" if result.get("verdict") == "usable" else "item_incomplete",
        retry_action=str(result.get("next_step") or ""),
        details=result,
    )
    _print_json_or_summary(response, args.json, f"Verify {item_id or args.target}: {result['verdict']} - {result['reason']}")
    if args.strict and result.get("verdict") != "usable":
        raise SystemExit(1)


def command_intake(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    ensure_library(library)
    request_id = event_id("intake")
    capture_args = argparse.Namespace(
        library=str(library),
        url=args.source,
        note=args.note,
        refresh=args.refresh,
        max_assets=args.max_assets,
        cookies_from_browser="",
        cookies_file="",
        clear_cookie_auth=False,
    )
    captured_output = io.StringIO()
    with contextlib.redirect_stdout(captured_output if args.json else sys.stdout):
        command_capture(capture_args)
    canonical = canonicalize_url(args.source)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key_for_url(canonical)) or item_by_url_hash(events, sha256_text(canonical, 16))
    if not item_id:
        raise SystemExit("Capture did not produce an item id")
    if args.attachment:
        attach_args = argparse.Namespace(
            library=str(library),
            target=item_id,
            media_path=args.attachment,
            note=args.note,
            max_assets=args.max_assets,
        )
        with contextlib.redirect_stdout(captured_output if args.json else sys.stdout):
            command_attach_media(attach_args)
    source = load_projected_source(library, item_id)
    facts = source.get("content_facts") or {}
    evaluation = evaluate_capture_source(source)
    analysis_results: list[dict[str, Any]] = []
    if source.get("status") == "captured":
        analysis_results = run_configured_analysis_pipeline(
            library,
            item_id,
            facts,
            text_profile_name=args.route,
        )
    note_path = next(iter((library / "items").glob(f"**/{item_id}/note.md")), None)
    pending = [result for result in analysis_results if str(result.get("status") or "").startswith("pending")]
    failed = [result for result in analysis_results if result.get("status") == "failed"]
    analysis_status = "failed" if failed else "pending_host_agent" if pending else "completed" if analysis_results else "pending"
    result = public_response(
        **public_response_context(library),
        item_id=item_id,
        capture_status=str(evaluation.get("verdict") or "unknown"),
        analysis_status=analysis_status,
        verification_status=str(evaluation.get("verification_status") or "not_verified"),
        limitations=[str(value) for value in (evaluation.get("limitations") or []) if value],
        model_route=args.route or (load_model_config(library).get("routes") or {}).get("text_analysis") or "",
        missing_capabilities=[str(item.get("role")) for item in pending + failed if item.get("role")],
        note_path=str(note_path) if note_path else "",
        error_code=(failed[0].get("error_code") if failed else pending[0].get("error_code") if pending else "") or "",
        retry_action=str(evaluation.get("next_step") or ""),
        details={"analysis_results": analysis_results, "status": source.get("status") or "unknown"},
    )
    result["request_id"] = request_id
    result["analysis_results"] = analysis_results
    result["status"] = source.get("status") or "unknown"
    _print_json_or_summary(result, args.json, f"Intake {item_id}: capture={result['capture_status']} analysis={analysis_status}\nNote: {result['note_path']}")


def setup_or_doctor(args: argparse.Namespace, mode: str) -> dict[str, Any]:
    library = resolve_library(args.library)
    ensure_library(library)
    requested_profile = str(getattr(args, "capability_profile", "") or "").strip()
    if requested_profile:
        if requested_profile not in CAPABILITY_PROFILES:
            raise SystemExit(f"Unknown capability profile: {requested_profile}")
        model_config = load_model_config(library)
        profile_defaults = default_model_config(capability_profile=requested_profile)
        model_config["capability_profile"] = requested_profile
        model_config["distribution"] = profile_defaults["distribution"]
        if not capability_profile_allows_semantic_vision(model_config):
            model_config.setdefault("routes", {}).pop("vision_analysis", None)
            host_agent = (model_config.get("profiles") or {}).get("host-agent")
            if isinstance(host_agent, dict) and host_agent.get("runtime") == "host-agent":
                host_agent["capabilities"] = profile_defaults["profiles"]["host-agent"]["capabilities"]
        write_model_config(library, model_config)
    if args.clear_cookie_auth or args.cookies_from_browser or args.cookies_file:
        update_capture_auth(
            library,
            cookies_from_browser=args.cookies_from_browser or "",
            cookies_file=args.cookies_file or "",
            clear=args.clear_cookie_auth,
        )
    existing = load_capabilities(library)
    packages = parse_csv_values(
        args.packages,
        list(existing.get("selected_packages") or DEFAULT_PACKAGES),
    )
    invalid_packages = [package for package in packages if package not in PLATFORM_PACKAGES]
    if invalid_packages:
        raise SystemExit(f"Unknown package(s): {', '.join(invalid_packages)}")
    disabled = list(existing.get("disabled_platforms") or [])
    for platform in args.disable_platform or []:
        if platform not in disabled:
            disabled.append(platform)
    for platform in args.enable_platform or []:
        if platform in disabled:
            disabled.remove(platform)
    capabilities = build_capabilities(library, packages, disabled, args.skip_network_checks)
    capabilities["last_command"] = mode
    write_capabilities(library, capabilities)
    return capabilities


def command_setup(args: argparse.Namespace) -> None:
    capabilities = setup_or_doctor(args, "setup")
    print(installation_statement(capabilities))
    print(f"Setup report: {setup_report_path(resolve_library(args.library))}")
    print(f"Capabilities: {config_path(resolve_library(args.library))}")


def command_doctor(args: argparse.Namespace) -> None:
    capabilities = setup_or_doctor(args, "doctor")
    print(installation_statement(capabilities))
    print(f"Overall status: {capabilities.get('overall_status')}")
    print(f"Setup blockers: {setup_blockers_path(resolve_library(args.library))}")


def command_verify(args: argparse.Namespace) -> None:
    capabilities = setup_or_doctor(args, "verify-platforms")
    print(installation_statement(capabilities))
    print("Platform verification:")
    for name, info in sorted((capabilities.get("platforms") or {}).items()):
        print(f"- {name}: {info.get('state')}")
    print(f"Setup report: {setup_report_path(resolve_library(args.library))}")


def command_status(args: argparse.Namespace) -> None:
    library = resolve_library(args.library)
    capabilities = load_capabilities(library)
    if not capabilities:
        print("content-intake is installed, but setup has not been completed.")
        print(f"Run setup for library: {library}")
        return
    print(installation_statement(capabilities))
    print(f"Overall status: {capabilities.get('overall_status')}")
    print(f"Generated: {capabilities.get('generated_at')}")
    for name, info in sorted((capabilities.get("platforms") or {}).items()):
        print(f"- {name}: {info.get('state')} (enabled={info.get('enabled')})")


def command_install_helper(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    requested = list(OPTIONAL_HELPERS) if args.helper == "all" else [args.helper]
    tools_dir = library.parent / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    report_lines = [
        "# Helper Install Report",
        "",
        f"Generated: {utc_now()}",
        f"Library: `{library}`",
        f"Tools directory: `{tools_dir}`",
        "",
    ]
    for helper in requested:
        meta = OPTIONAL_HELPERS.get(helper)
        if not meta:
            report_lines.extend([f"## {helper}", "", "- status: unknown helper", ""])
            continue
        target = tools_dir / str(meta["aliases"][0])
        existing_path = external_tool_path(library, list(meta["aliases"]))
        report_lines.extend([f"## {helper}", "", f"- purpose: {meta['purpose']}", f"- repo: {meta['repo']}"])
        if existing_path and not args.update:
            report_lines.extend([f"- status: already configured", f"- path: `{existing_path}`", ""])
            continue
        if existing_path and args.update:
            git_dir = Path(existing_path) / ".git"
            if not git_dir.exists():
                report_lines.extend([f"- status: skipped", f"- reason: existing path is not a git checkout: `{existing_path}`", ""])
                continue
            try:
                result = subprocess.run(
                    ["git", "-C", existing_path, "pull", "--ff-only"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=240,
                )
            except Exception as exc:  # noqa: BLE001
                report_lines.extend([f"- status: failed", f"- error: {exc}", ""])
                continue
            report_lines.extend(
                [
                    f"- status: {'updated' if result.returncode == 0 else 'failed'}",
                    f"- path: `{existing_path}`",
                    f"- stdout: {(result.stdout or '').strip()[-1200:] or 'empty'}",
                    f"- stderr: {(result.stderr or '').strip()[-1200:] or 'empty'}",
                    "",
                ]
            )
            continue
        if target.exists():
            report_lines.extend([f"- status: skipped", f"- reason: target already exists: `{target}`", ""])
            continue
        try:
            result = subprocess.run(
                ["git", "clone", "--depth", "1", str(meta["repo"]), str(target)],
                check=False,
                capture_output=True,
                text=True,
                timeout=480,
            )
        except Exception as exc:  # noqa: BLE001
            report_lines.extend([f"- status: failed", f"- error: {exc}", ""])
            continue
        report_lines.extend(
            [
                f"- status: {'installed' if result.returncode == 0 else 'failed'}",
                f"- path: `{target}`",
                f"- stdout: {(result.stdout or '').strip()[-1200:] or 'empty'}",
                f"- stderr: {(result.stderr or '').strip()[-1200:] or 'empty'}",
                "",
            ]
        )
    report_path = library / "queues" / f"helper-install-{today()}-{sha256_text(utc_now(), 6)}.md"
    report_path.write_text("\n".join(report_lines).strip() + "\n", encoding="utf-8")
    existing_capabilities = load_capabilities(library)
    capabilities = build_capabilities(
        library,
        list(existing_capabilities.get("selected_packages") or DEFAULT_PACKAGES),
        list(existing_capabilities.get("disabled_platforms") or []),
        skip_network=args.skip_network,
    )
    write_capabilities(library, capabilities)
    print(f"Helper install report: {report_path}")
    print(installation_statement(capabilities))


def command_init(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    rebuild_index(library)
    print(f"Initialized content library: {library}")


def command_prepare_video_account(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    platform = detect_platform(canonical)
    if platform != "wechat-video-account":
        raise SystemExit(f"prepare-video-account only accepts WeChat Video Account URLs, got platform: {platform}")

    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    if not item_id:
        item_id = item_slug(platform, url_hash)
        item_dir = item_dir_for(library, item_id)
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "final_url": canonical,
            "platform": platform,
            "title": f"Video Account capture pending: {source_url}",
            "content_type": "video",
            "item_dir": relpath(item_dir, library),
            "error": "Video Account share link requires user-authorized local playback capture before full evidence is available.",
            "next_step": "Run prepare-video-account, capture the media with a configured helper, then import-evidence into this item.",
            "platform_capability_state": capability_for_capture(library, platform).get("state", "") or "unconfigured",
            "user_note": args.note or "",
            "source_key": source_key,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)

    helper_name = args.helper
    external = external_downloader_snapshot(library)
    helper = dict(((external.get("helpers") or {}).get(helper_name) or {}))
    export_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else library / "queues" / "video-account-capture" / item_id
    export_root.mkdir(parents=True, exist_ok=True)
    report_path = library / "queues" / f"video-account-capture-{today()}-{sha256_text(item_id + utc_now(), 6)}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    python_cmd = shlex.quote(sys.executable)
    script_cmd = shlex.quote(str(Path(__file__).resolve()))
    library_cmd = shlex.quote(str(library))
    url_cmd = shlex.quote(source_url)
    export_cmd = shlex.quote(str(export_root))
    helper_executable = str(helper.get("executable") or "")
    if helper_name == "wx_channels_download" and helper_executable:
        helper_run = f"sudo {shlex.quote(helper_executable)}"
    elif helper_executable:
        helper_run = shlex.quote(helper_executable)
    else:
        helper_run = f"{python_cmd} {script_cmd} install-helper {shlex.quote(helper_name)} --library {library_cmd} --skip-network"

    import_command = (
        f"{python_cmd} {script_cmd} import-evidence {url_cmd} {export_cmd} "
        f"--library {library_cmd} --platform wechat-video-account "
        "--note 'Imported from user-authorized Video Account local capture.'"
    )
    verify_command = (
        f"{python_cmd} {script_cmd} capture-test-matrix --library {library_cmd} "
        f"--case {shlex.quote('视频号=' + item_id)} --strict"
    )
    capture_command = (
        f"{python_cmd} {script_cmd} capture-content {url_cmd} --library {library_cmd} "
        "--note 'Initial Video Account link shell saved before local media import.'"
    )

    lines = [
        "# Video Account Capture Preparation",
        "",
        f"Generated: {utc_now()}",
        f"Source URL: `{source_url}`",
        f"Canonical URL: `{canonical}`",
        f"Item: `{item_id}`",
        f"Source key: `{source_key}`",
        f"Export folder: `{export_root}`",
        "",
        "## Current Helper",
        "",
        f"- helper: `{helper_name}`",
        f"- state: `{helper.get('state') or 'not_configured'}`",
        f"- path: `{helper.get('path') or ''}`",
        f"- executable: `{helper_executable or ''}`",
        f"- purpose: {helper.get('purpose') or ''}",
        "",
        "## What This Means",
        "",
        "The raw Video Account share link does not expose full video evidence to normal HTTP capture.",
        "This preparation file keeps the original link as the material identity and gives a repeatable path for importing user-authorized media evidence.",
        "",
        "## Steps",
        "",
        "1. Make sure the link shell exists as a material card:",
        "",
        "```bash",
        capture_command,
        "```",
        "",
        "2. Start the local helper with user approval. For wx_channels_download, the first run may install a certificate and local proxy according to that tool's documentation:",
        "",
        "```bash",
        helper_run,
        "```",
        "",
        "3. In logged-in WeChat desktop, open the target Video Account link, let the video start playing, and use the helper's download button or output panel.",
        "",
        f"4. Put the downloaded video, transcript, m3u8, or output folder under `{export_root}`.",
        "",
        "5. Import the captured evidence back into the original item:",
        "",
        "```bash",
        import_command,
        "```",
        "",
        "6. Verify that the material is usable:",
        "",
        "```bash",
        verify_command,
        "```",
        "",
        "## Acceptance Criteria",
        "",
        "- transcript or audio evidence is saved",
        "- visual frames are saved",
        "- frame OCR or visual storyboard is saved",
        "- the matrix verdict becomes `usable`",
        "",
        "## Privacy Boundary",
        "",
        "Do not import cookies, HAR files, browser state, or debug logs. `import-evidence` skips sensitive sidecars and focuses on media/text/manifest evidence.",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    append_event(
        library,
        "video_account_capture_prepared",
        item_id,
        source_url,
        url_hash,
        {
            "canonical_url": canonical,
            "source_key": source_key,
            "helper": helper_name,
            "helper_state": helper.get("state", "not_configured"),
            "helper_path": helper.get("path", ""),
            "helper_executable": helper_executable,
            "export_folder": str(export_root),
            "report": relpath(report_path, library),
            "import_command": import_command,
            "verify_command": verify_command,
            "note": args.note or "",
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    print(f"Prepared Video Account capture for item: {item_id}")
    print(f"Report: {report_path}")
    print(f"Export folder: {export_root}")
    print(f"Note: {note_path}")


def command_prepare_short_video(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    if getattr(args, "clear_cookie_auth", False) or getattr(args, "cookies_from_browser", "") or getattr(args, "cookies_file", ""):
        update_capture_auth(
            library,
            cookies_from_browser=getattr(args, "cookies_from_browser", "") or "",
            cookies_file=getattr(args, "cookies_file", "") or "",
            clear=bool(getattr(args, "clear_cookie_auth", False)),
        )

    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    platform = detect_platform(canonical)
    if platform not in {"douyin", "tiktok"}:
        raise SystemExit(f"prepare-short-video only accepts Douyin/TikTok URLs, got platform: {platform}")

    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    if not item_id:
        item_id = item_slug(platform, url_hash)
        item_dir = item_dir_for(library, item_id)
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "final_url": canonical,
            "platform": platform,
            "title": f"Short-video capture pending: {source_url}",
            "content_type": "video",
            "item_dir": relpath(item_dir, library),
            "error": "Short-video platform may require fresh cookies/login before full media evidence is available.",
            "next_step": "Configure a user-authorized cookie source, retry capture, or import helper output into this item.",
            "platform_capability_state": capability_for_capture(library, platform).get("state", "") or "unconfigured",
            "user_note": args.note or "",
            "source_key": source_key,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)

    export_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else library / "queues" / "short-video-capture" / item_id
    export_root.mkdir(parents=True, exist_ok=True)
    report_path = library / "queues" / f"short-video-capture-{today()}-{sha256_text(item_id + utc_now(), 6)}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    external = external_downloader_snapshot(library)
    helper = dict(((external.get("helpers") or {}).get("douyin_tiktok_downloader") or {}))
    helper_path = str(helper.get("path") or "")
    helper_executable = str(helper.get("executable") or "")
    auth_summary = yt_dlp_auth_summary(library)

    python_cmd = shlex.quote(sys.executable)
    script_cmd = shlex.quote(str(Path(__file__).resolve()))
    library_cmd = shlex.quote(str(library))
    url_cmd = shlex.quote(source_url)
    export_cmd = shlex.quote(str(export_root))
    platform_label = "抖音" if platform == "douyin" else "TikTok"

    if auth_summary.get("mode") == "cookies_from_browser":
        auth_setup_command = f"{python_cmd} {script_cmd} setup --library {library_cmd} --cookies-from-browser {shlex.quote(str(auth_summary.get('value') or 'chrome'))}"
    elif auth_summary.get("mode") == "cookies_file":
        auth_setup_command = f"{python_cmd} {script_cmd} setup --library {library_cmd} --cookies-file {shlex.quote(str(auth_summary.get('value') or ''))}"
    else:
        auth_setup_command = f"{python_cmd} {script_cmd} setup --library {library_cmd} --cookies-from-browser chrome"

    retry_command = (
        f"{python_cmd} {script_cmd} capture-content {url_cmd} --library {library_cmd} --refresh "
        f"--note 'Retry {platform} capture after user-authorized cookie setup.'"
    )
    import_command = (
        f"{python_cmd} {script_cmd} import-evidence {url_cmd} {export_cmd} "
        f"--library {library_cmd} --platform {platform} "
        "--note 'Imported from user-authorized short-video helper output.'"
    )
    verify_command = (
        f"{python_cmd} {script_cmd} capture-test-matrix --library {library_cmd} "
        f"--case {shlex.quote(platform_label + '=' + item_id)} --strict"
    )
    if helper_executable:
        helper_run = shlex.quote(helper_executable)
    elif helper_path:
        helper_run = f"cd {shlex.quote(helper_path)} && {python_cmd} main.py"
    else:
        helper_run = f"{python_cmd} {script_cmd} install-helper douyin_tiktok_downloader --library {library_cmd} --skip-network"

    lines = [
        "# Short Video Capture Preparation",
        "",
        f"Generated: {utc_now()}",
        f"Platform: `{platform}`",
        f"Source URL: `{source_url}`",
        f"Canonical URL: `{canonical}`",
        f"Item: `{item_id}`",
        f"Source key: `{source_key}`",
        f"Export folder: `{export_root}`",
        "",
        "## Cookie/Auth State",
        "",
        f"- yt-dlp auth: `{auth_summary.get('state')}`; mode={auth_summary.get('mode') or 'none'}; {auth_summary.get('error') or 'configured'}",
        "",
        "## Optional Helper",
        "",
        "- helper: `douyin_tiktok_downloader`",
        f"- state: `{helper.get('state') or 'not_configured'}`",
        f"- path: `{helper_path}`",
        f"- executable: `{helper_executable}`",
        f"- purpose: {helper.get('purpose') or ''}",
        "",
        "## What This Means",
        "",
        "Douyin and some TikTok links often need a fresh user-authorized cookie source before full video evidence can be captured.",
        "The skill stores only the cookie source reference, not cookie contents. If direct capture still fails, put a helper download/export into the evidence folder and import it back into the same item.",
        "",
        "## Steps",
        "",
        "1. Configure a user-authorized cookie source for yt-dlp:",
        "",
        "```bash",
        auth_setup_command,
        "```",
        "",
        "2. Retry direct capture:",
        "",
        "```bash",
        retry_command,
        "```",
        "",
        "3. If direct capture still fails, run the optional helper according to its interactive prompts and place downloaded output under the export folder:",
        "",
        "```bash",
        helper_run,
        "```",
        "",
        f"4. Put the downloaded video, transcript, m3u8, or helper output folder under `{export_root}`.",
        "",
        "5. Import the captured evidence back into the original item:",
        "",
        "```bash",
        import_command,
        "```",
        "",
        "6. Verify that the material is usable:",
        "",
        "```bash",
        verify_command,
        "```",
        "",
        "## Acceptance Criteria",
        "",
        "- transcript or audio evidence is saved",
        "- visual frames are saved",
        "- frame OCR or visual storyboard is saved",
        "- the matrix verdict becomes `usable`",
        "",
        "## Privacy Boundary",
        "",
        "Do not paste cookie values into this report or commit cookie files. Keep cookie files under `.secrets/` or use browser-cookie references.",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    append_event(
        library,
        "short_video_capture_prepared",
        item_id,
        source_url,
        url_hash,
        {
            "canonical_url": canonical,
            "source_key": source_key,
            "platform": platform,
            "yt_dlp_auth_state": auth_summary.get("state", ""),
            "yt_dlp_auth_mode": auth_summary.get("mode", ""),
            "helper": "douyin_tiktok_downloader",
            "helper_state": helper.get("state", "not_configured"),
            "helper_path": helper_path,
            "helper_executable": helper_executable,
            "export_folder": str(export_root),
            "report": relpath(report_path, library),
            "retry_command": retry_command,
            "import_command": import_command,
            "verify_command": verify_command,
            "note": args.note or "",
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    print(f"Prepared short-video capture for item: {item_id}")
    print(f"Report: {report_path}")
    print(f"Export folder: {export_root}")
    print(f"Note: {note_path}")


def command_douyin_doctor(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    if getattr(args, "clear_cookie_auth", False) or getattr(args, "cookies_from_browser", "") or getattr(args, "cookies_file", ""):
        update_capture_auth(
            library,
            cookies_from_browser=getattr(args, "cookies_from_browser", "") or "",
            cookies_file=getattr(args, "cookies_file", "") or "",
            clear=bool(getattr(args, "clear_cookie_auth", False)),
        )

    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    platform = detect_platform(canonical)
    if platform != "douyin":
        raise SystemExit(f"douyin-doctor only accepts Douyin URLs, got platform: {platform}")

    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    if not item_id:
        item_id = item_slug(platform, url_hash)
        item_dir = item_dir_for(library, item_id)
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "final_url": canonical,
            "platform": platform,
            "title": f"Douyin capture pending: {source_url}",
            "content_type": "video",
            "item_dir": relpath(item_dir, library),
            "error": "Douyin capture has not succeeded yet.",
            "next_step": "Run douyin-doctor, retry with a fresh browser cookie source, or import user-authorized helper output.",
            "platform_capability_state": capability_for_capture(library, platform).get("state", "") or "unconfigured",
            "user_note": args.note or "",
            "source_key": source_key,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)
        events = load_events(library)

    item_events = events_for_item(events, item_id)
    payload = latest_capture_payload(item_events)
    auth_summary = yt_dlp_auth_summary(library)
    profiles = browser_profile_snapshots(getattr(args, "browser", "chrome") or "chrome", include_cookie_names=not getattr(args, "skip_cookie_name_check", False))
    external = external_downloader_snapshot(library)
    helper = dict(((external.get("helpers") or {}).get("douyin_tiktok_downloader") or {}))
    runtime = dict(helper.get("runtime") or {})
    export_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else library / "queues" / "short-video-capture" / item_id
    export_root.mkdir(parents=True, exist_ok=True)
    report_path = Path(args.output).expanduser().resolve() if args.output else library / "queues" / f"douyin-doctor-{today()}-{sha256_text(item_id + utc_now(), 6)}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    cookie_names = {
        name
        for profile in profiles
        for name in (((profile.get("cookies") or {}).get("names") or []))
    }
    has_s_v_web_id = "s_v_web_id" in cookie_names
    has_odin_tt = "odin_tt" in cookie_names
    has_passport_csrf = "passport_csrf_token" in cookie_names
    ytdlp_error = str(payload.get("yt_dlp_error") or payload.get("error") or "")

    blockers: list[str] = []
    if "Fresh cookies" in ytdlp_error:
        blockers.append("yt-dlp failed at Douyin web-detail extraction and reported fresh cookies are needed.")
    if auth_summary.get("mode") != "cookies_from_browser" and auth_summary.get("mode") != "cookies_file":
        blockers.append("No yt-dlp cookie source is configured.")
    if profiles and not has_s_v_web_id and auth_summary.get("mode") == "cookies_from_browser":
        blockers.append("The inspected browser profile does not expose an `s_v_web_id` cookie name for Douyin.")
    if runtime.get("cookie_state") == "empty":
        blockers.append("DouK/TikTokDownloader has no Douyin Cookie configured.")
    if runtime.get("encipher_state") == "missing":
        blockers.append("DouK/TikTokDownloader has no `encipher.py`; some endpoints may fail if encrypted parameters are required.")
    if not blockers:
        blockers.append("No local configuration blocker was detected; retry capture, then inspect the newest yt-dlp error if it still fails.")

    python_cmd = shlex.quote(sys.executable)
    script_cmd = shlex.quote(str(Path(__file__).resolve()))
    library_cmd = shlex.quote(str(library))
    url_cmd = shlex.quote(source_url)
    export_cmd = shlex.quote(str(export_root))
    browser = getattr(args, "browser", "chrome") or "chrome"
    default_profile = next((p for p in profiles if p.get("profile") == "Default"), profiles[0] if profiles else {})
    browser_profile_value = f"{browser}:{default_profile.get('profile')}" if default_profile.get("profile") else browser
    auth_setup_command = f"{python_cmd} {script_cmd} setup --library {library_cmd} --cookies-from-browser {shlex.quote(browser_profile_value)}"
    retry_command = (
        f"{python_cmd} {script_cmd} capture-content {url_cmd} --library {library_cmd} --refresh "
        f"--cookies-from-browser {shlex.quote(browser_profile_value)} "
        "--note 'Retry Douyin capture after douyin-doctor auth diagnostics.'"
    )
    prepare_command = (
        f"{python_cmd} {script_cmd} prepare-short-video {url_cmd} --library {library_cmd} "
        f"--cookies-from-browser {shlex.quote(browser_profile_value)}"
    )
    import_command = (
        f"{python_cmd} {script_cmd} import-evidence {url_cmd} {export_cmd} "
        f"--library {library_cmd} --platform douyin "
        "--note 'Imported from user-authorized Douyin helper output after douyin-doctor.'"
    )
    verify_command = (
        f"{python_cmd} {script_cmd} capture-test-matrix --library {library_cmd} "
        f"--case {shlex.quote('抖音=' + item_id)} --strict"
    )
    helper_path = str(helper.get("path") or "")
    helper_executable = str(helper.get("executable") or "")
    if helper_executable:
        helper_run = shlex.quote(helper_executable)
    elif helper_path:
        helper_run = f"cd {shlex.quote(helper_path)} && {python_cmd} main.py"
    else:
        helper_run = f"{python_cmd} {script_cmd} install-helper douyin_tiktok_downloader --library {library_cmd} --skip-network"

    profile_lines = []
    if profiles:
        for profile in profiles:
            cookies = dict(profile.get("cookies") or {})
            names = ", ".join(cookies.get("names") or []) or "none detected"
            profile_lines.append(
                f"- `{profile.get('browser')}:{profile.get('profile')}` ({profile.get('display_name')}): "
                f"cookie-db={cookies.get('state', 'skipped')}; names={names}; "
                f"host_rows={cookies.get('host_count', 0)}; error={cookies.get('error') or 'none'}"
            )
    else:
        profile_lines.append(f"- No `{browser}` profile directory was found on this machine.")

    lines = [
        "# Douyin Capture Doctor",
        "",
        f"Generated: {utc_now()}",
        f"Source URL: `{source_url}`",
        f"Canonical URL: `{canonical}`",
        f"Item: `{item_id}`",
        f"Export folder: `{export_root}`",
        "",
        "## Current Verdict",
        "",
        "Douyin is not solved by QR login alone. The current reliable path is: try yt-dlp with a specific authorized browser/cookie source, then fall back to DouK/TikTokDownloader or another user-authorized export and import that output into the same item.",
        "",
        "## Current Blockers",
        "",
        *[f"- {blocker}" for blocker in blockers],
        "",
        "## Last Capture Evidence",
        "",
        f"- capture completeness: `{payload.get('capture_completeness') or 'unknown'}`",
        f"- evidence quality: `{payload.get('evidence_quality') or 'unknown'}`",
        f"- yt-dlp auth mode: `{payload.get('yt_dlp_auth_mode') or auth_summary.get('mode') or 'none'}`",
        f"- yt-dlp error: `{ytdlp_error or 'none'}`",
        "",
        "## Browser Cookie Name Check",
        "",
        "Only cookie names are inspected here; cookie values are not printed or saved.",
        "",
        *profile_lines,
        "",
        f"- has `s_v_web_id`: `{has_s_v_web_id}`",
        f"- has `odin_tt`: `{has_odin_tt}`",
        f"- has `passport_csrf_token`: `{has_passport_csrf}`",
        "",
        "## DouK / TikTokDownloader State",
        "",
        f"- helper state: `{helper.get('state') or 'not_configured'}`",
        f"- helper path: `{helper_path}`",
        f"- python runtime: `{runtime.get('python') or ''}`",
        f"- settings path: `{runtime.get('settings_path') or ''}`",
        f"- Douyin cookie: `{runtime.get('cookie_state') or 'unknown'}`",
        f"- encipher.py: `{runtime.get('encipher_state') or 'unknown'}`",
        f"- next step: {helper.get('next_step') or runtime.get('next_step') or ''}",
        "",
        "## Fixed Recovery Path",
        "",
        "1. Configure the explicit browser profile for yt-dlp:",
        "",
        "```bash",
        auth_setup_command,
        "```",
        "",
        "2. Retry direct capture:",
        "",
        "```bash",
        retry_command,
        "```",
        "",
        "3. If direct capture still returns fresh-cookie or web-detail errors, run the helper and export downloaded output into the evidence folder:",
        "",
        "```bash",
        helper_run,
        "```",
        "",
        "DouK's current docs recommend copying a browser Network Cookie that contains `odin_tt`; its QR-login path is marked invalid. If DouK reports encrypted-parameter failures, add a user-provided `encipher.py` in the helper root.",
        "",
        "4. Import helper output back into the original item:",
        "",
        "```bash",
        import_command,
        "```",
        "",
        "5. Verify the item has transcript/audio, visual frames, and storyboard/OCR:",
        "",
        "```bash",
        verify_command,
        "```",
        "",
        "## Preparation Command",
        "",
        "```bash",
        prepare_command,
        "```",
        "",
        "## Privacy Boundary",
        "",
        "Do not paste cookie values into Markdown reports, Git commits, or chat logs. Keep raw Cookie files under `library/.secrets/` if a cookie file is used.",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    append_event(
        library,
        "douyin_auth_diagnosed",
        item_id,
        source_url,
        url_hash,
        {
            "canonical_url": canonical,
            "source_key": source_key,
            "report": relpath(report_path, library),
            "export_folder": str(export_root),
            "yt_dlp_auth_state": auth_summary.get("state", ""),
            "yt_dlp_auth_mode": auth_summary.get("mode", ""),
            "yt_dlp_auth_value": auth_summary.get("value", ""),
            "yt_dlp_error": ytdlp_error,
            "browser": browser,
            "profiles": profiles,
            "has_s_v_web_id": has_s_v_web_id,
            "has_odin_tt": has_odin_tt,
            "helper_state": helper.get("state") or "",
            "helper_cookie_state": runtime.get("cookie_state") or "",
            "helper_encipher_state": runtime.get("encipher_state") or "",
            "blockers": blockers,
            "retry_command": retry_command,
            "import_command": import_command,
            "verify_command": verify_command,
            "note": args.note or "",
        },
    )
    print(f"Generated Douyin doctor report: {report_path}")
    print(f"Item: {item_id}")
    print(f"Export folder: {export_root}")


def powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def write_douk_runner_script(
    export_root: Path,
    *,
    helper_path: str,
    link_file: Path,
    python_executable: str,
    platform_name: str | None = None,
) -> Path:
    platform_name = platform_name or os.name
    if platform_name == "nt":
        script_path = export_root / "run-douk-download.ps1"
        script_lines = [
            "$ErrorActionPreference = 'Stop'",
            f"Set-Location -LiteralPath {powershell_quote(helper_path)}",
            f"$inputLines = @('2', '2', {powershell_quote(str(link_file))}, 'Q') -join \"`n\"",
            f"($inputLines + \"`n\") | & {powershell_quote(python_executable)} 'main.py'",
        ]
    else:
        script_path = export_root / "run-douk-download.sh"
        script_lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            f"cd {shlex.quote(helper_path)}",
            f"printf '2\\n2\\n%s\\nQ\\n' {shlex.quote(str(link_file))} | {shlex.quote(python_executable)} main.py",
        ]
    script_path.write_text("\n".join(script_lines) + "\n", encoding="utf-8")
    if platform_name != "nt":
        try:
            script_path.chmod(0o700)
        except OSError:
            pass
    return script_path


def command_douyin_configure_helper(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    platform = detect_platform(canonical)
    if platform != "douyin":
        raise SystemExit(f"douyin-configure-helper only accepts Douyin URLs, got platform: {platform}")

    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    if not item_id:
        item_id = item_slug(platform, url_hash)
        item_dir = item_dir_for(library, item_id)
        append_event(
            library,
            "capture_failed",
            item_id,
            source_url,
            url_hash,
            {
                "source_url": source_url,
                "canonical_url": canonical,
                "final_url": canonical,
                "platform": platform,
                "title": f"Douyin helper capture pending: {source_url}",
                "content_type": "video",
                "item_dir": relpath(item_dir, library),
                "error": "Douyin helper has not imported evidence yet.",
                "next_step": "Run douyin-configure-helper, run the generated DouK script, then import-evidence.",
                "platform_capability_state": capability_for_capture(library, platform).get("state", "") or "unconfigured",
                "user_note": args.note or "",
                "source_key": source_key,
            },
        )

    export_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else library / "queues" / "short-video-capture" / item_id
    export_root.mkdir(parents=True, exist_ok=True)
    secrets_dir = library / ".secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    try:
        secrets_dir.chmod(0o700)
    except OSError:
        pass

    browser_source = args.cookies_from_browser.strip() or str(yt_dlp_auth_summary(library).get("value") or "chrome:Default")
    output_cookie_file = Path(args.output_cookie_file).expanduser().resolve() if args.output_cookie_file else secrets_dir / f"douyin-cookies-{sha256_text(item_id + today(), 8)}.txt"
    ytdlp_path = find_executable("yt-dlp", library_tool_dirs(library))
    tmp_cookie = None
    export_error = ""
    if args.cookies_file:
        source_cookie_file = Path(args.cookies_file).expanduser().resolve()
        entries = parse_netscape_cookies(source_cookie_file)
    else:
        if not ytdlp_path:
            raise SystemExit("yt-dlp is required to export browser cookies. Run setup/doctor and install yt-dlp first.")
        tmp_handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=secrets_dir, prefix="douyin-browser-cookies-", suffix=".tmp", delete=False)
        tmp_cookie = Path(tmp_handle.name)
        tmp_handle.write("# Netscape HTTP Cookie File\n")
        tmp_handle.close()
        try:
            result = subprocess.run(
                [
                    ytdlp_path,
                    "--cookies-from-browser",
                    browser_source,
                    "--cookies",
                    str(tmp_cookie),
                    "--simulate",
                    "--no-download",
                    source_url,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            export_error = (result.stderr or result.stdout or "").strip()[:800]
            entries = parse_netscape_cookies(tmp_cookie)
        finally:
            try:
                if tmp_cookie and tmp_cookie.exists():
                    tmp_cookie.unlink()
            except OSError:
                pass

    filtered_entries = write_filtered_cookie_file(entries, output_cookie_file)
    cookie_header, cookie_names = cookie_header_from_entries(filtered_entries)
    if not filtered_entries or not cookie_header:
        raise SystemExit(f"No Douyin cookies were exported. yt-dlp/browser output: {export_error or 'empty cookie file'}")

    helper = dict(((external_downloader_snapshot(library).get("helpers") or {}).get("douyin_tiktok_downloader") or {}))
    helper_path = str(helper.get("path") or "")
    if not helper_path:
        raise SystemExit("DouK/TikTokDownloader is not installed under the library/project tools folder. Run install-helper douyin_tiktok_downloader first.")
    helper_root = Path(helper_path)
    settings_path = helper_root / "Volume" / "settings.json"
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            settings = {}
    else:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    if not getattr(args, "no_write_douk_settings", False):
        settings["cookie"] = cookie_header
        settings["root"] = str(export_root)
        settings["folder_name"] = "Download"
        settings["download"] = True
        settings_path.write_text(json.dumps(settings, ensure_ascii=False, indent=4), encoding="utf-8")

    link_file = export_root / "douyin-links.txt"
    link_file.write_text(source_url + "\n", encoding="utf-8")
    runtime = dict(helper_python_runtime_snapshot("douyin_tiktok_downloader", helper_path, library) or {})
    script_path = write_douk_runner_script(
        export_root,
        helper_path=helper_path,
        link_file=link_file,
        python_executable=str(runtime.get("python") or sys.executable),
    )

    python_cli = shlex.quote(sys.executable)
    cli_script = shlex.quote(str(Path(__file__).resolve()))
    library_cmd = shlex.quote(str(library))
    url_cmd = shlex.quote(source_url)
    export_cmd = shlex.quote(str(export_root))
    import_command = (
        f"{python_cli} {cli_script} import-evidence {url_cmd} {export_cmd} "
        f"--library {library_cmd} --platform douyin "
        "--note 'Imported from configured DouK/TikTokDownloader output.'"
    )
    verify_command = (
        f"{python_cli} {cli_script} capture-test-matrix --library {library_cmd} "
        f"--case {shlex.quote('抖音=' + item_id)} --strict"
    )
    report_path = library / "queues" / f"douyin-helper-config-{today()}-{sha256_text(item_id + utc_now(), 6)}.md"
    required_names = ["s_v_web_id", "odin_tt", "passport_csrf_token"]
    missing_required = [name for name in required_names if name not in cookie_names]
    lines = [
        "# Douyin Helper Configuration",
        "",
        f"Generated: {utc_now()}",
        f"Item: `{item_id}`",
        f"Source URL: `{source_url}`",
        f"Filtered cookie file: `{output_cookie_file}`",
        f"Cookie names exported: `{len(cookie_names)}`",
        f"Required-name check: missing `{', '.join(missing_required) if missing_required else 'none'}`",
        f"DouK settings: `{settings_path}`",
        f"Evidence folder: `{export_root}`",
        f"Link file: `{link_file}`",
        f"Run script: `{script_path}`",
        "",
        "Cookie values are intentionally not printed in this report.",
        "",
        "## Run DouK",
        "",
        "```bash",
        shlex.quote(str(script_path)),
        "```",
        "",
        "If DouK reports encrypted-parameter errors, add a user-provided `encipher.py` to the helper root and rerun the script.",
        "",
        "## Import Evidence",
        "",
        "```bash",
        import_command,
        "```",
        "",
        "## Verify",
        "",
        "```bash",
        verify_command,
        "```",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    append_event(
        library,
        "douyin_helper_configured",
        item_id,
        source_url,
        url_hash,
        {
            "canonical_url": canonical,
            "source_key": source_key,
            "report": relpath(report_path, library),
            "filtered_cookie_file": str(output_cookie_file),
            "cookie_name_count": len(cookie_names),
            "has_s_v_web_id": "s_v_web_id" in cookie_names,
            "has_odin_tt": "odin_tt" in cookie_names,
            "has_passport_csrf_token": "passport_csrf_token" in cookie_names,
            "missing_required_cookie_names": missing_required,
            "helper_path": helper_path,
            "settings_path": str(settings_path),
            "settings_written": not getattr(args, "no_write_douk_settings", False),
            "link_file": str(link_file),
            "run_script": str(script_path),
            "export_folder": str(export_root),
            "import_command": import_command,
            "verify_command": verify_command,
            "yt_dlp_export_error": export_error,
            "note": args.note or "",
        },
    )
    print(f"Configured Douyin helper for item: {item_id}")
    print(f"Report: {report_path}")
    print(f"Run script: {script_path}")
    print(f"Export folder: {export_root}")


def command_douyin_run_f2(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    if getattr(args, "clear_cookie_auth", False) or getattr(args, "cookies_from_browser", "") or getattr(args, "cookies_file", ""):
        update_capture_auth(
            library,
            cookies_from_browser=getattr(args, "cookies_from_browser", "") or "",
            cookies_file=getattr(args, "cookies_file", "") or "",
            clear=bool(getattr(args, "clear_cookie_auth", False)),
        )

    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    platform = detect_platform(canonical)
    if platform != "douyin":
        raise SystemExit(f"douyin-run-f2 only accepts Douyin URLs, got platform: {platform}")

    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    if not item_id:
        item_id = item_slug(platform, url_hash)
    item_events = events_for_item(events, item_id)
    previous_payload = latest_capture_payload(item_events)
    item_dir = item_dir_from_payload(library, previous_payload, item_id)
    previous_versions = [
        int((event.get("payload") or {}).get("version", 0))
        for event in item_events
        if event.get("type") == "capture"
    ]
    version = max(previous_versions or [0]) + 1
    blob_dir = library / "blobs" / item_id / f"v{version:03d}"
    blob_dir.mkdir(parents=True, exist_ok=True)
    output_root = (
        Path(args.output_dir).expanduser().resolve()
        if args.output_dir
        else library / "queues" / "short-video-capture" / item_id / f"f2-v{version:03d}"
    )
    run = run_f2_douyin_download(
        library,
        canonical,
        item_id,
        output_root,
        timeout=max(60, int(args.timeout or 600)),
        cookies_from_browser=getattr(args, "cookies_from_browser", "") or "",
        cookies_file=getattr(args, "cookies_file", "") or "",
    )
    title = str(args.title or previous_payload.get("title") or item_id)
    evidence = f2_douyin_evidence_from_run(library, blob_dir, canonical, item_id, run, args.max_assets, title=title)
    if evidence:
        payload = {
            **evidence,
            "source_url": source_url,
            "canonical_url": canonical,
            "final_url": str(evidence.get("final_url") or canonical),
            "platform": "douyin",
            "title": str(evidence.get("title") or title),
            "version": version,
            "item_dir": relpath(item_dir, library),
            "analysis_status": "pending",
            "platform_capability_state": str(previous_payload.get("platform_capability_state") or capability_for_capture(library, platform).get("state", "") or "unconfigured"),
            "source_key": source_key,
            "user_note": args.note or "",
        }
        append_event(library, "capture", item_id, source_url, url_hash, payload)
        append_event(
            library,
            "douyin_f2_capture_completed",
            item_id,
            source_url,
            url_hash,
            {
                "version": version,
                "output_root": str(output_root),
                "f2_run_manifest": payload.get("f2_run_manifest", ""),
                "capture_completeness": payload.get("capture_completeness", ""),
                "evidence_quality": payload.get("evidence_quality", ""),
                "note": args.note or "",
            },
        )
        note_path = project_item(library, item_id)
        rebuild_index(library)
        print(f"F2 captured Douyin item: {item_id}")
        print(f"Note: {note_path}")
        print(f"Output folder: {output_root}")
        return

    error = str(run.get("error") or "F2 did not produce usable Douyin evidence.")
    payload = {
        "source_url": source_url,
        "canonical_url": canonical,
        "final_url": canonical,
        "platform": platform,
        "title": f"F2 Douyin capture failed: {source_url}",
        "content_type": "video",
        "item_dir": relpath(item_dir, library),
        "error": error,
        "next_step": "Check Douyin cookie freshness, F2 availability, and network access; then rerun douyin-run-f2 or attach/import authorized media.",
        "platform_capability_state": capability_for_capture(library, platform).get("state", "") or "unconfigured",
        "user_note": args.note or "",
        "source_key": source_key,
        "f2_status": run.get("status", ""),
        "f2_output_root": str(output_root),
        "f2_run_manifest": relpath(Path(str(run.get("run_manifest"))), library) if run.get("run_manifest") and Path(str(run.get("run_manifest"))).exists() and Path(str(run.get("run_manifest"))).is_relative_to(library) else str(run.get("run_manifest") or ""),
        "f2_cookie_source_mode": run.get("cookie_source_mode", ""),
    }
    append_event(library, "capture_failed", item_id, source_url, url_hash, payload)
    append_event(
        library,
        "douyin_f2_capture_failed",
        item_id,
        source_url,
        url_hash,
        {
            "version": version,
            "output_root": str(output_root),
            "status": run.get("status", ""),
            "error": error,
            "f2_run_manifest": payload.get("f2_run_manifest", ""),
            "note": args.note or "",
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    print(f"F2 Douyin capture failed and was recorded: {item_id}")
    print(f"Note: {note_path}")
    print(f"Output folder: {output_root}")


def command_douyin_save_cookie_header(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    if args.cookie_header_file:
        source_path = Path(args.cookie_header_file).expanduser().resolve()
        if not source_path.exists():
            raise SystemExit(f"Cookie header file not found: {source_path}")
        raw = source_path.read_text(encoding="utf-8", errors="replace")
        source_label = str(source_path)
    elif args.from_stdin:
        raw = sys.stdin.read()
        source_label = "stdin"
    else:
        raise SystemExit("Provide --cookie-header-file or --from-stdin. Do not paste raw Cookie values into chat or command history.")

    header, cookie_names = normalize_cookie_header(raw)
    if not header:
        raise SystemExit("No valid Cookie header pairs were found.")
    secrets_dir = library / ".secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    try:
        secrets_dir.chmod(0o700)
    except OSError:
        pass
    output = Path(args.output).expanduser().resolve() if args.output else secrets_dir / "douyin-cookie-header.txt"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(header + "\n", encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass
    update_douyin_cookie_header_auth(library, output, cookie_names)

    required_names = ["s_v_web_id", "odin_tt", "passport_csrf_token"]
    missing_required = [name for name in required_names if name not in cookie_names]
    report_path = library / "queues" / f"douyin-cookie-header-{today()}-{sha256_text(str(output) + utc_now(), 6)}.md"
    lines = [
        "# Douyin Cookie Header Configuration",
        "",
        f"Generated: {utc_now()}",
        f"Cookie header file: `{output}`",
        f"Source: `{source_label}`",
        f"Cookie names exported: `{len(cookie_names)}`",
        f"Required-name check: missing `{', '.join(missing_required) if missing_required else 'none'}`",
        "",
        "Cookie values are intentionally not printed in this report.",
        "",
        "## Next Test",
        "",
        "```bash",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} douyin-run-f2 <douyin-url> --library {shlex.quote(str(library))}",
        "```",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    append_event(
        library,
        "douyin_cookie_header_configured",
        "",
        "",
        "",
        {
            "report": relpath(report_path, library),
            "cookie_header_file": str(output),
            "cookie_name_count": len(cookie_names),
            "has_s_v_web_id": "s_v_web_id" in cookie_names,
            "has_odin_tt": "odin_tt" in cookie_names,
            "has_passport_csrf_token": "passport_csrf_token" in cookie_names,
            "missing_required_cookie_names": missing_required,
            "source": source_label,
            "note": args.note or "",
        },
    )
    print(f"Configured Douyin Cookie header: {output}")
    print(f"Report: {report_path}")
    if missing_required:
        print(f"Warning: missing recommended cookie names: {', '.join(missing_required)}")


def command_prepare_web_article(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    platform = detect_platform(canonical)
    if platform in {"youtube", "bilibili", "douyin", "tiktok", "wechat-video-account", "web-video"}:
        raise SystemExit(f"prepare-web-article expects an article/webpage URL, got video platform: {platform}")

    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    item_id = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    if not item_id:
        item_id = item_slug(platform, url_hash)
        item_dir = item_dir_for(library, item_id)
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "final_url": canonical,
            "platform": platform,
            "title": f"Web article capture pending: {source_url}",
            "content_type": "article",
            "item_dir": relpath(item_dir, library),
            "error": "Webpage may require browser visibility, security-check completion, login, or manual export before full text evidence is available.",
            "next_step": "Run prepare-web-article, save browser-visible HTML/Markdown/text into the export folder, then import-evidence into this item.",
            "platform_capability_state": capability_for_capture(library, platform).get("state", "") or "unconfigured",
            "user_note": args.note or "",
            "source_key": source_key,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)

    export_root = Path(args.output_dir).expanduser().resolve() if args.output_dir else library / "queues" / "web-article-capture" / item_id
    export_root.mkdir(parents=True, exist_ok=True)
    report_path = library / "queues" / f"web-article-capture-{today()}-{sha256_text(item_id + utc_now(), 6)}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)

    python_cmd = shlex.quote(sys.executable)
    script_cmd = shlex.quote(str(Path(__file__).resolve()))
    library_cmd = shlex.quote(str(library))
    url_cmd = shlex.quote(source_url)
    export_cmd = shlex.quote(str(export_root))
    retry_command = (
        f"{python_cmd} {script_cmd} capture-content {url_cmd} --library {library_cmd} --refresh "
        "--note 'Retry webpage capture after browser-visible access check.'"
    )
    import_command = (
        f"{python_cmd} {script_cmd} import-evidence {url_cmd} {export_cmd} "
        f"--library {library_cmd} --platform {platform} "
        "--note 'Imported from user-authorized browser-visible article export.'"
    )
    verify_command = (
        f"{python_cmd} {script_cmd} capture-test-matrix --library {library_cmd} "
        f"--case {shlex.quote('网页=' + item_id)} --strict"
    )

    lines = [
        "# Web Article Capture Preparation",
        "",
        f"Generated: {utc_now()}",
        f"Platform: `{platform}`",
        f"Source URL: `{source_url}`",
        f"Canonical URL: `{canonical}`",
        f"Item: `{item_id}`",
        f"Source key: `{source_key}`",
        f"Export folder: `{export_root}`",
        "",
        "## What This Means",
        "",
        "The direct HTTP capture may be blocked by a security check, login wall, paywall, or JavaScript-only rendering.",
        "This preparation file keeps the original URL as the material identity and gives a repeatable path for importing browser-visible article evidence.",
        "",
        "## Steps",
        "",
        "1. Retry direct capture after any browser-visible access check is complete:",
        "",
        "```bash",
        retry_command,
        "```",
        "",
        "2. If direct capture still sees a challenge page, open the source URL in a normal browser where you have access.",
        "",
        "3. Save one of these into the export folder:",
        "",
        f"- browser `Save Page As` HTML under `{export_root}`",
        f"- copied article body as `{export_root / 'article.md'}` or `{export_root / 'article.txt'}`",
        f"- exported readable HTML/text from an authorized browser extension under `{export_root}`",
        "",
        "4. Import the captured evidence back into the original item:",
        "",
        "```bash",
        import_command,
        "```",
        "",
        "5. Verify that the material is usable:",
        "",
        "```bash",
        verify_command,
        "```",
        "",
        "## Acceptance Criteria",
        "",
        "- substantial clean article text is saved",
        "- the matrix verdict becomes `usable`",
        "- access challenge text is not treated as source content",
        "",
        "## Privacy Boundary",
        "",
        "Do not import cookies, HAR files, browser state, or debug logs. Import only article text/HTML/assets you are allowed to save.",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    append_event(
        library,
        "web_article_capture_prepared",
        item_id,
        source_url,
        url_hash,
        {
            "canonical_url": canonical,
            "source_key": source_key,
            "platform": platform,
            "export_folder": str(export_root),
            "report": relpath(report_path, library),
            "retry_command": retry_command,
            "import_command": import_command,
            "verify_command": verify_command,
            "note": args.note or "",
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    print(f"Prepared web article capture for item: {item_id}")
    print(f"Report: {report_path}")
    print(f"Export folder: {export_root}")
    print(f"Note: {note_path}")


def command_capture(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    if getattr(args, "clear_cookie_auth", False) or getattr(args, "cookies_from_browser", "") or getattr(args, "cookies_file", ""):
        update_capture_auth(
            library,
            cookies_from_browser=getattr(args, "cookies_from_browser", "") or "",
            cookies_file=getattr(args, "cookies_file", "") or "",
            clear=bool(getattr(args, "clear_cookie_auth", False)),
        )
    source_url = args.url.strip()
    canonical = canonicalize_url(source_url)
    url_hash = sha256_text(canonical, 16)
    source_key = source_key_for_url(canonical) or source_key_for_url(source_url)
    events = load_events(library)
    existing_item = item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    existing_item_events = events_for_item(events, existing_item) if existing_item else []
    has_successful_capture = bool(latest_event(existing_item_events, "capture"))
    if existing_item and has_successful_capture and not args.refresh:
        if args.note:
            append_event(
                library,
                "user_signal_added",
                existing_item,
                source_url,
                url_hash,
                {"note": args.note, "canonical_url": canonical, "source_key": source_key},
            )
        note_path = project_item(library, existing_item)
        rebuild_index(library)
        print(f"Duplicate URL. Updated existing item: {existing_item}")
        print(f"Note: {note_path}")
        return
    platform = detect_platform(canonical)
    item_id = existing_item or item_slug(platform, url_hash)
    item_dir = item_dir_for(library, item_id)
    capability = capability_for_capture(library, platform)
    capability_state = capability.get("state", "")
    if capability_state in BLOCKING_PLATFORM_STATES:
        reasons = capability.get("reasons") or []
        reason_text = "; ".join(str(reason) for reason in reasons) or f"Platform capability state is {capability_state}."
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "platform": platform,
            "title": f"Capture pending: {source_url}",
            "content_type": content_type_for(platform),
            "item_dir": relpath(item_dir, library),
            "error": reason_text,
            "next_step": "Run `setup` or `doctor`, enable the platform if desired, and pass platform checks before promising full capture.",
            "platform_capability_state": capability_state,
            "platform_capability": capability,
            "user_note": args.note or "",
            "source_key": source_key,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)
        note_path = project_item(library, item_id)
        rebuild_index(library)
        print(f"Capture was not attempted because platform is {capability_state}: {item_id}")
        print(f"Note: {note_path}")
        return
    if capability_state == "partial":
        print(f"Warning: platform {platform} is only partial in capabilities config; capture will save best-effort evidence.")
    item_events = events_for_item(events, item_id)
    previous_versions = [
        int((event.get("payload") or {}).get("version", 0))
        for event in item_events
        if event.get("type") == "capture"
    ]
    version = max(previous_versions or [0]) + 1
    append_event(
        library,
        "capture_started",
        item_id,
        source_url,
        url_hash,
        {
            "canonical_url": canonical,
            "platform": platform,
            "version": version,
            "stage": "capture_evidence",
            "item_dir": relpath(item_dir, library),
            "source_key": source_key,
        },
    )
    try:
        evidence = capture_evidence(library, item_id, version, canonical, args.max_assets)
        evidence = normalize_adapter_result(evidence, platform=platform, source_url=source_url)
        evidence = enrich_static_image_evidence(library, evidence)
        final_hash = sha256_text(evidence.get("canonical_url") or canonical, 16)
        payload = {
            **evidence,
            "source_url": source_url,
            "user_note": args.note or "",
            "version": version,
            "item_dir": relpath(item_dir, library),
            "analysis_status": "pending",
            "platform_capability_state": capability_state or "unconfigured",
            "source_key": evidence.get("source_key") or source_key,
        }
        append_event(library, "capture", item_id, source_url, final_hash, payload)
        if final_hash != url_hash:
            append_event(
                library,
                "user_signal_added",
                item_id,
                source_url,
                url_hash,
                {"note": "redirected-url-alias", "canonical_url": canonical, "redirected_url_hash": final_hash},
            )
    except KeyboardInterrupt:
        retry_action = "Rerun capture-content for this URL; the interrupted attempt was preserved as a retryable failure."
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "platform": platform,
            "title": f"Capture interrupted: {source_url}",
            "content_type": content_type_for(platform),
            "item_dir": relpath(item_dir, library),
            "error": "Capture was interrupted by the user.",
            "failed_stage": "capture_evidence",
            "retry_action": retry_action,
            "next_step": retry_action,
            "platform_capability_state": capability_state or "unconfigured",
            "user_note": args.note or "",
            "source_key": source_key,
            "version": version,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)
        project_item(library, item_id)
        rebuild_index(library)
        raise
    except Exception as exc:  # noqa: BLE001 - capture failure must be recorded.
        retry_action = "Open the source manually, confirm access/login, then provide accessible text or retry capture."
        payload = {
            "source_url": source_url,
            "canonical_url": canonical,
            "platform": platform,
            "title": f"Capture failed: {source_url}",
            "content_type": "unknown",
            "item_dir": relpath(item_dir, library),
            "error": str(exc),
            "failed_stage": "capture_evidence",
            "retry_action": retry_action,
            "next_step": retry_action,
            "platform_capability_state": capability_state or "unconfigured",
            "user_note": args.note or "",
            "source_key": source_key,
        }
        append_event(library, "capture_failed", item_id, source_url, url_hash, payload)
    note_path = project_item(library, item_id)
    rebuild_index(library)
    item_events_after = events_for_item(load_events(library), item_id)
    if latest_event(item_events_after, "capture_failed") and not latest_event(item_events_after, "capture"):
        print(f"Capture failed and was recorded: {item_id}")
    else:
        print(f"Captured item: {item_id}")
    print(f"Note: {note_path}")


def command_attach_media(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    media_path = Path(args.media_path).expanduser().resolve()
    if not media_path.exists():
        raise SystemExit(f"Media file not found: {media_path}")
    media_uri = media_path.as_uri()
    if not is_local_media_uri(media_uri):
        raise SystemExit(f"Unsupported media file type: {media_path.suffix}")

    target = args.target.strip()
    events = load_events(library)
    item_id = resolve_case_item_id(library, target)
    target_is_url = bool(re.match(r"^[a-z][a-z0-9+.-]*://", target))
    canonical = canonicalize_url(target) if target_is_url else ""
    source_url = target if target_is_url else ""
    source_key = source_key_for_url(canonical) if canonical else ""

    if not item_id and target_is_url:
        platform = detect_platform(canonical)
        url_hash = sha256_text(canonical, 16)
        item_id = item_slug(platform, url_hash)
    if not item_id:
        raise SystemExit(f"Could not resolve target item or URL: {target}")

    item_events = events_for_item(events, item_id)
    previous_payload = latest_capture_payload(item_events)
    if previous_payload:
        source_url = str(previous_payload.get("source_url") or previous_payload.get("final_url") or previous_payload.get("canonical_url") or source_url)
        canonical = str(previous_payload.get("canonical_url") or canonical or source_url)
        source_key = str(previous_payload.get("source_key") or source_key_for_url(canonical) or source_key)
    elif not source_url:
        source_url = target
        canonical = target
    platform = str(previous_payload.get("platform") or detect_platform(canonical or source_url))
    item_dir = item_dir_from_payload(library, previous_payload, item_id)
    previous_versions = [
        int((event.get("payload") or {}).get("version", 0))
        for event in item_events
        if event.get("type") == "capture"
    ]
    version = max(previous_versions or [0]) + 1
    blob_dir = library / "blobs" / item_id / f"v{version:03d}"
    blob_dir.mkdir(parents=True, exist_ok=True)
    evidence = capture_local_media_evidence(library, blob_dir, media_uri, args.max_assets)
    if not evidence:
        raise SystemExit(f"Could not attach media evidence: {media_path}")
    evidence = normalize_adapter_result(evidence, platform=platform, source_url=source_url)
    evidence = enrich_static_image_evidence(library, evidence)

    local_quality = str(evidence.get("evidence_quality") or "local_media_file")
    local_completeness = str(evidence.get("capture_completeness") or "local_media_metadata")
    title = str(previous_payload.get("title") or evidence.get("title") or item_id)
    payload = {
        **evidence,
        "source_url": source_url,
        "canonical_url": canonical or source_url,
        "final_url": str(previous_payload.get("final_url") or canonical or source_url),
        "platform": platform,
        "title": title,
        "version": version,
        "item_dir": relpath(item_dir, library),
        "analysis_status": "pending",
        "platform_capability_state": str(previous_payload.get("platform_capability_state") or capability_for_capture(library, platform).get("state", "") or "unconfigured"),
        "source_key": source_key or source_key_for_url(canonical or source_url),
        "capture_method": "manual_media_attach",
        "attached_media_original_path": str(media_path),
        "manual_media_source_path": evidence.get("source_path", ""),
        "evidence_quality": f"manual_{local_quality}",
        "capture_completeness": f"manual_media_{local_completeness}",
        "user_note": args.note or "",
        "platform_evidence": {
            **(evidence.get("platform_evidence") or {}),
            "attached_to_item_id": item_id,
            "attached_to_source_url": source_url,
            "manual_media_original_path": str(media_path),
            "local_media_source_path": evidence.get("source_path", ""),
        },
    }
    url_hash = sha256_text(canonical or source_url or item_id, 16)
    append_event(library, "capture", item_id, source_url, url_hash, payload)
    append_event(
        library,
        "manual_media_attached",
        item_id,
        source_url,
        url_hash,
        {
            "media_path": str(media_path),
            "version": version,
            "note": args.note or "",
            "source_path": evidence.get("source_path", ""),
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    print(f"Attached media evidence to item: {item_id}")
    print(f"Note: {note_path}")


def command_import_evidence(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    evidence_path = Path(args.evidence_path).expanduser().resolve()
    if not evidence_path.exists():
        raise SystemExit(f"Evidence path not found: {evidence_path}")

    target = args.target.strip()
    events = load_events(library)
    item_id = resolve_case_item_id(library, target)
    target_is_url = bool(re.match(r"^[a-z][a-z0-9+.-]*://", target))
    canonical = canonicalize_url(target) if target_is_url else ""
    source_url = target if target_is_url else ""
    source_key = source_key_for_url(canonical) if canonical else ""

    if not item_id and target_is_url:
        platform = detect_platform(canonical)
        url_hash = sha256_text(canonical, 16)
        item_id = item_slug(platform, url_hash)
    if not item_id:
        raise SystemExit(f"Could not resolve target item or URL: {target}")

    item_events = events_for_item(events, item_id)
    previous_payload = latest_capture_payload(item_events)
    if previous_payload:
        source_url = str(previous_payload.get("source_url") or previous_payload.get("final_url") or previous_payload.get("canonical_url") or source_url)
        canonical = str(previous_payload.get("canonical_url") or canonical or source_url)
        source_key = str(previous_payload.get("source_key") or source_key_for_url(canonical) or source_key)
    elif not source_url:
        source_url = target
        canonical = target
    platform = str(args.platform or previous_payload.get("platform") or detect_platform(canonical or source_url))
    title = str(args.title or previous_payload.get("title") or evidence_path.stem or item_id)
    item_dir = item_dir_from_payload(library, previous_payload, item_id)
    previous_versions = [
        int((event.get("payload") or {}).get("version", 0))
        for event in item_events
        if event.get("type") == "capture"
    ]
    version = max(previous_versions or [0]) + 1
    blob_dir = library / "blobs" / item_id / f"v{version:03d}"
    blob_dir.mkdir(parents=True, exist_ok=True)

    evidence = capture_external_evidence_import(
        library,
        blob_dir,
        evidence_path,
        source_url or canonical,
        platform,
        title,
        args.max_assets,
    )
    evidence = normalize_adapter_result(evidence, platform=platform, source_url=source_url)
    evidence = enrich_static_image_evidence(library, evidence)
    payload = {
        **evidence,
        "source_url": source_url,
        "canonical_url": canonical or source_url,
        "final_url": str(previous_payload.get("final_url") or canonical or source_url),
        "platform": platform,
        "title": title,
        "version": version,
        "item_dir": relpath(item_dir, library),
        "analysis_status": "pending",
        "platform_capability_state": str(previous_payload.get("platform_capability_state") or capability_for_capture(library, platform).get("state", "") or "unconfigured"),
        "source_key": source_key or source_key_for_url(canonical or source_url),
        "capture_method": "external_evidence_import",
        "external_evidence_original_path": str(evidence_path),
        "user_note": args.note or "",
    }
    url_hash = sha256_text(canonical or source_url or item_id, 16)
    append_event(library, "capture", item_id, source_url, url_hash, payload)
    append_event(
        library,
        "external_evidence_imported",
        item_id,
        source_url,
        url_hash,
        {
            "evidence_path": str(evidence_path),
            "version": version,
            "note": args.note or "",
            "source_path": evidence.get("source_path", ""),
            "capture_completeness": evidence.get("capture_completeness", ""),
            "evidence_quality": evidence.get("evidence_quality", ""),
        },
    )
    note_path = project_item(library, item_id)
    rebuild_index(library)
    print(f"Imported external evidence to item: {item_id}")
    print(f"Note: {note_path}")


def command_promote_version(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    events = load_events(library)
    item_events = events_for_item(events, args.item_id)
    if not item_events:
        raise SystemExit(f"No events found for item_id: {args.item_id}")
    capture_events = [event for event in item_events if event.get("type") == "capture"]
    selected: dict[str, Any] | None = None
    for event in capture_events:
        payload = event.get("payload") or {}
        if int(payload.get("version", 0) or 0) == args.version:
            selected = event
            break
    if not selected:
        raise SystemExit(f"No capture version {args.version} found for item_id: {args.item_id}")
    previous_versions = [
        int((event.get("payload") or {}).get("version", 0))
        for event in capture_events
    ]
    new_version = max(previous_versions or [0]) + 1
    payload = dict(selected.get("payload") or {})
    source_url = str(payload.get("source_url") or selected.get("source_url") or "")
    canonical = str(payload.get("canonical_url") or source_url)
    payload["version"] = new_version
    payload["capture_method"] = "promote_previous_version"
    payload["promoted_from_version"] = args.version
    payload["user_note"] = args.note or f"Promoted previous evidence version v{args.version:03d}."
    payload["analysis_status"] = "pending"
    append_event(
        library,
        "capture",
        args.item_id,
        source_url,
        sha256_text(canonical or source_url or args.item_id, 16),
        payload,
    )
    append_event(
        library,
        "version_promoted",
        args.item_id,
        source_url,
        sha256_text(canonical or source_url or args.item_id, 16),
        {"from_version": args.version, "to_version": new_version, "note": args.note or ""},
    )
    note_path = project_item(library, args.item_id)
    rebuild_index(library)
    print(f"Promoted {args.item_id} v{args.version:03d} to current version marker v{new_version:03d}")
    print(f"Note: {note_path}")


def command_analyze(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    try:
        analysis = local_analysis(library, args.item_id)
        events = load_events(library)
        item_events = events_for_item(events, args.item_id)
        capture = latest_event(item_events, "capture")
        if not capture:
            raise SystemExit(f"No capture event for {args.item_id}")
        append_event(
            library,
            "analysis_draft_generated",
            args.item_id,
            capture.get("source_url", ""),
            capture.get("url_hash", ""),
            {
                **analysis,
                "draft_status": "compatibility_only",
                "formal_analysis_status": "pending",
            },
        )
    except Exception as exc:  # noqa: BLE001
        append_event(library, "analysis_failed", args.item_id, "", "", {"error": str(exc)})
        raise
    note_path = project_item(library, args.item_id)
    rebuild_index(library)
    print(f"Generated compatibility analysis draft: {args.item_id}")
    print(f"Note: {note_path}")


def command_normalize_transcript(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    item_events = events_for_item(load_events(library), args.item_id)
    capture = latest_event(item_events, "capture")
    if not capture:
        raise SystemExit(f"No capture event for {args.item_id}")
    payload = dict(capture.get("payload") or {})
    transcript_rel = str(payload.get("transcript_json_path") or "")
    transcript_json = library / transcript_rel
    if not transcript_rel or not transcript_json.exists():
        raise SystemExit(f"No transcript JSON for {args.item_id}")

    result = postprocess_transcript_files(library, transcript_json)
    payload.update({key: value for key, value in result.items() if key != "status"})
    payload["asr_model"] = result.get("model", payload.get("asr_model", ""))
    payload["capture_method"] = "transcript_language_postprocess"
    payload["analysis_status"] = "pending"
    source_url = str(payload.get("source_url") or capture.get("source_url") or "")
    url_hash = str(capture.get("url_hash") or sha256_text(source_url or args.item_id, 16))
    append_event(library, "capture", args.item_id, source_url, url_hash, payload)
    append_event(
        library,
        "transcript_postprocessed",
        args.item_id,
        source_url,
        url_hash,
        {
            "transcript_language": result.get("transcript_language", ""),
            "transcript_text_variant": result.get("transcript_text_variant", ""),
            "translation_status": result.get("translation_status", ""),
            "translation_model": result.get("translation_model", {}),
            "transcript_text_path": result.get("transcript_text_path", ""),
            "transcript_original_path": result.get("transcript_original_path", ""),
        },
    )
    note_path = project_item(library, args.item_id)
    rebuild_index(library)
    print(f"Transcript normalized: {args.item_id}")
    print(f"Language: {result.get('transcript_language') or 'unknown'}")
    print(f"Text variant: {result.get('transcript_text_variant') or 'unknown'}")
    print(f"Translation: {result.get('translation_status') or 'unknown'}")
    print(f"Note: {note_path}")


def command_search(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    results = search_library(library, args.query, args.limit)
    append_event(library, "search_performed", "", "", "", {"query": args.query, "result_item_ids": [r["item_id"] for r in results]})
    print(render_search_results(args.query, results))


def command_reuse(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    results = search_library(library, args.topic, args.limit)
    append_event(library, "reuse_performed", "", "", "", {"topic": args.topic, "result_item_ids": [r["item_id"] for r in results]})
    print(render_reuse(args.topic, results))


def command_weekly(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    rebuild_all_projections(library)
    events = load_events(library)
    preferences = build_preferences(events)
    sources = iter_projected_sources(library)
    interest_path = write_interest_model(library, preferences)
    readme_path = write_library_readme(library, sources, preferences)
    weekly_path = write_weekly_review(library, preferences, sources)
    append_event(
        library,
        "weekly_review_generated",
        "",
        "",
        "",
        {
            "week": week_id(),
            "interest_model": relpath(interest_path, library),
            "readme": relpath(readme_path, library),
            "weekly": relpath(weekly_path, library),
        },
    )
    print(f"Weekly review: {weekly_path}")
    print(f"Interest model: {interest_path}")


def command_recommend(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    events = load_events(library)
    preferences = [pref for pref in build_preferences(events) if pref["status"] != "rejected"]
    lines = [f"# Recommendation Seeds: {args.direction}", ""]
    if not preferences:
        lines.extend(
            [
                "No repeated local preference hypotheses are available yet.",
                "",
                "- Capture and reuse more materials before asking for personalized recommendations.",
            ]
        )
    else:
        for pref in preferences[: args.limit]:
            lines.extend(
                [
                    f"## {pref['term']}",
                    "",
                    f"- Recommendation basis: {pref['wording']}",
                    f"- Evidence items: {', '.join('`' + item + '`' for item in pref['evidence_items'])}",
                    "- Candidate expansion: find 3-5 high-quality accounts, companies, papers, tools, or cases around this term.",
                    "- Verification rule: check current external sources before treating this as a research shortlist.",
                    "",
                ]
            )
    append_event(
        library,
        "recommendation_generated",
        "",
        "",
        "",
        {"direction": args.direction, "preference_ids": [pref["preference_id"] for pref in preferences[: args.limit]]},
    )
    print("\n".join(lines))


def command_reject(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    append_event(
        library,
        "preference_rejected",
        "",
        "",
        "",
        {"preference_id": args.preference_id, "reason": args.reason or ""},
    )
    print(f"Recorded rejected preference: {args.preference_id}")


def command_feedback(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    append_event(
        library,
        "feedback_added",
        args.item_id,
        "",
        "",
        {"feedback": args.feedback},
    )
    print(f"Recorded feedback for item: {args.item_id}")


TEST_TEMPLATE_PLATFORMS = [
    ("wechat-official-account", "微信公众号文章"),
    ("wechat-video-account", "视频号"),
    ("xiaohongshu", "小红书图文"),
    ("xiaohongshu", "小红书视频"),
    ("bilibili", "B站"),
    ("youtube", "YouTube"),
    ("douyin", "抖音"),
    ("generic-web", "网页文章，36氪/虎嗅/其他"),
]


def empty_test_case(platform: str, label: str) -> dict[str, str]:
    return {
        "label": label,
        "platform": platform,
        "url": "",
        "item_id": "",
        "note": "",
        "media_path": "",
        "evidence_path": "",
    }


def render_test_template_markdown(cases: list[dict[str, str]]) -> str:
    lines = [
        "# Content Intake Test Batch Template",
        "",
        "填写链接后运行 `test-batch`。视频号可以填写录屏文件路径；网页安全检测页可以填写浏览器导出的正文/HTML文件夹。",
        "",
    ]
    for index, case in enumerate(cases, 1):
        lines.extend(
            [
                f"## {index}. {case['label']}",
                "",
                f"- platform: {case['platform']}",
                "- url: ",
                "- item_id: ",
                "- note: ",
                "- media_path: ",
                "- evidence_path: ",
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def command_generate_test_template(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    cases = [empty_test_case(platform, label) for platform, label in TEST_TEMPLATE_PLATFORMS]
    output = Path(args.output).expanduser() if args.output else library / "queues" / f"test-batch-template-{today()}.{args.format}"
    if not output.is_absolute():
        output = library / output
    output.parent.mkdir(parents=True, exist_ok=True)
    if args.format == "json":
        output.write_text(json.dumps(cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        output.write_text(render_test_template_markdown(cases), encoding="utf-8")
    print(f"Generated test template: {output}")


def parse_test_batch_json(path: Path) -> list[dict[str, str]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("cases") or payload.get("items") or payload.get("tests") or []
    if not isinstance(payload, list):
        raise SystemExit(f"JSON test batch must be a list or contain cases/items/tests: {path}")
    cases: list[dict[str, str]] = []
    for index, item in enumerate(payload, 1):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("link") or item.get("source_url") or "").strip()
        item_id = str(item.get("item_id") or item.get("id") or "").strip()
        label = str(item.get("label") or item.get("name") or item.get("platform") or url or item_id or f"case-{index}").strip()
        cases.append(
            {
                "label": label,
                "platform": str(item.get("platform") or "").strip(),
                "url": url,
                "item_id": item_id,
                "note": str(item.get("note") or item.get("why") or item.get("intent") or item.get("user_signal") or "").strip(),
                "media_path": str(item.get("media_path") or item.get("recording_path") or item.get("local_file") or "").strip(),
                "evidence_path": str(item.get("evidence_path") or item.get("export_path") or item.get("folder") or "").strip(),
            }
        )
    return [case for case in cases if case.get("url") or case.get("item_id")]


def parse_markdown_key_value(line: str) -> tuple[str, str] | None:
    cleaned = line.strip().lstrip("-*0123456789. ").strip()
    if not cleaned:
        return None
    for separator in [":", "："]:
        if separator in cleaned:
            key, value = cleaned.split(separator, 1)
            return key.strip().lower(), value.strip()
    return None


def parse_test_batch_markdown(path: Path) -> list[dict[str, str]]:
    cases: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    section = ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading = re.match(r"^(?:#+\s*)?(?:【)?([^#【】]+?)(?:】)?$", line)
        if line.startswith("#") or (line.startswith("【") and line.endswith("】")):
            section = re.sub(r"^[#\s]+", "", line).strip("【】 ").strip()
            continue
        url_match = re.search(r"https?://\S+", line)
        key_value = parse_markdown_key_value(line)
        if url_match:
            if current and (current.get("url") or current.get("item_id")):
                cases.append(current)
            url = url_match.group(0).rstrip("，,。)")
            current = empty_test_case("", section or f"case-{len(cases) + 1}")
            current["url"] = url
            if key_value and key_value[0] in {"label", "标题", "平台"}:
                current["label"] = key_value[1] or current["label"]
            continue
        if not current:
            continue
        if not key_value:
            continue
        key, value = key_value
        if key in {"platform", "平台"}:
            current["platform"] = value
        elif key in {"label", "name", "标题", "名称"}:
            current["label"] = value or current["label"]
        elif key in {"item_id", "item", "素材id", "素材卡"}:
            current["item_id"] = value
        elif key in {"note", "why", "intent", "我为什么想保存", "为什么保存", "用户意图"}:
            current["note"] = value
        elif key in {"media_path", "recording_path", "录屏文件路径", "录屏路径", "本地视频", "本地文件路径"}:
            current["media_path"] = value
        elif key in {"evidence_path", "export_path", "导出文件夹", "正文导出", "证据路径"}:
            current["evidence_path"] = value
    if current and (current.get("url") or current.get("item_id")):
        cases.append(current)
    return cases


def load_test_batch_cases(path: Path) -> list[dict[str, str]]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return parse_test_batch_json(path)
    return parse_test_batch_markdown(path)


def normalize_test_case(case: dict[str, str], index: int) -> dict[str, str]:
    url = str(case.get("url") or "").strip()
    item_id = str(case.get("item_id") or "").strip()
    platform = str(case.get("platform") or "").strip()
    if not platform and url:
        platform = detect_platform(url)
    label = str(case.get("label") or platform or url or item_id or f"case-{index}").strip()
    return {
        "label": label,
        "platform": platform,
        "url": url,
        "item_id": item_id,
        "note": str(case.get("note") or "").strip(),
        "media_path": str(case.get("media_path") or "").strip(),
        "evidence_path": str(case.get("evidence_path") or "").strip(),
    }


def testcase_target(case: dict[str, str]) -> str:
    return case.get("item_id") or case.get("url") or ""


def case_item_after_action(library: Path, case: dict[str, str]) -> str:
    if case.get("item_id"):
        return case["item_id"]
    if case.get("url"):
        return resolve_case_item_id(library, case["url"])
    return ""


def run_case_capture(library: Path, case: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    url = case.get("url", "")
    item_id = case.get("item_id", "")
    note = case.get("note", "")
    media_path = case.get("media_path", "")
    evidence_path = case.get("evidence_path", "")
    actions: list[str] = []
    errors: list[str] = []
    target = url or item_id
    if not target:
        return {"actions": actions, "errors": ["missing url or item_id"], "item_id": ""}
    try:
        if url and not args.skip_capture and not media_path and not evidence_path:
            command_capture(
                argparse.Namespace(
                    url=url,
                    library=str(library),
                    note=note,
                    refresh=args.refresh,
                    max_assets=args.max_assets,
                    cookies_from_browser=args.cookies_from_browser or "",
                    cookies_file=args.cookies_file or "",
                    clear_cookie_auth=False,
                )
            )
            actions.append("capture-content")
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)) and getattr(exc, "code", 1) not in {0, None}:
            errors.append(f"capture-content: {exc}")
        elif not isinstance(exc, SystemExit):
            errors.append(f"capture-content: {exc}")
    if url and (media_path or evidence_path) and not args.skip_capture:
        try:
            command_capture(
                argparse.Namespace(
                    url=url,
                    library=str(library),
                    note=note or "Test-batch link shell capture before local evidence import.",
                    refresh=args.refresh,
                    max_assets=args.max_assets,
                    cookies_from_browser=args.cookies_from_browser or "",
                    cookies_file=args.cookies_file or "",
                    clear_cookie_auth=False,
                )
            )
            actions.append("capture-content")
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)) and getattr(exc, "code", 1) not in {0, None}:
                errors.append(f"capture-content before evidence import: {exc}")
            elif not isinstance(exc, SystemExit):
                errors.append(f"capture-content before evidence import: {exc}")
    if media_path:
        media = Path(media_path).expanduser()
        try:
            command_attach_media(
                argparse.Namespace(
                    target=target,
                    media_path=str(media),
                    library=str(library),
                    note=note or "Test-batch user-authorized media attachment.",
                    max_assets=args.max_assets,
                )
            )
            actions.append("attach-media")
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)) and getattr(exc, "code", 1) not in {0, None}:
                errors.append(f"attach-media: {exc}")
            elif not isinstance(exc, SystemExit):
                errors.append(f"attach-media: {exc}")
    if evidence_path:
        evidence = Path(evidence_path).expanduser()
        try:
            command_import_evidence(
                argparse.Namespace(
                    target=target,
                    evidence_path=str(evidence),
                    library=str(library),
                    note=note or "Test-batch user-authorized evidence import.",
                    platform=case.get("platform", ""),
                    title="",
                    max_assets=args.max_assets,
                )
            )
            actions.append("import-evidence")
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)) and getattr(exc, "code", 1) not in {0, None}:
                errors.append(f"import-evidence: {exc}")
            elif not isinstance(exc, SystemExit):
                errors.append(f"import-evidence: {exc}")
    resolved_item_id = case_item_after_action(library, case)
    if resolved_item_id and args.analyze:
        try:
            command_analyze(argparse.Namespace(item_id=resolved_item_id, library=str(library)))
            actions.append("analyze-content")
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)) and getattr(exc, "code", 1) not in {0, None}:
                errors.append(f"analyze-content: {exc}")
            elif not isinstance(exc, SystemExit):
                errors.append(f"analyze-content: {exc}")
    return {"actions": actions, "errors": errors, "item_id": resolved_item_id}


def failure_bucket(row: dict[str, Any], source: dict[str, Any]) -> tuple[str, str]:
    facts = source.get("content_facts") or {}
    platform = str(row.get("platform") or facts.get("platform") or "")
    reason = str(row.get("reason") or "")
    access_challenge = str(facts.get("access_challenge") or "")
    yt_dlp_error = str(facts.get("yt_dlp_error") or "")
    if platform == "wechat-video-account":
        return "waiting_recording_import", "视频号需要录屏或本机微信播放 helper 输出后再导入。"
    if platform == "douyin" or "Fresh cookies" in reason or "Fresh cookies" in yt_dlp_error:
        return "waiting_douyin_auth_or_helper", "抖音需要确认网页扫码登录/Cookie/DouK 输出后再导入。"
    if access_challenge or "security_check" in reason or "Access challenge" in reason:
        return "waiting_browser_article_export", "网页返回安全检测或登录墙，需要浏览器可见正文/HTML 导出后导入。"
    if row.get("verdict") == "missing":
        return "waiting_capture", "没有找到素材卡投影，需要先抓取或重建投影。"
    return "investigate_capture", "需要查看素材卡 source.json 和 errors.md 后决定下一步。"


def render_failure_queue(rows: list[dict[str, Any]], library: Path) -> str:
    lines = ["# Test Batch Failure Queue", "", f"Generated: {utc_now()}", ""]
    failed = [row for row in rows if row.get("verdict") != "usable"]
    if not failed:
        lines.append("No failures. All cases are usable.")
        return "\n".join(lines) + "\n"
    lines.extend(["| Label | Item | Verdict | Bucket | Required Action |", "|---|---|---|---|---|"])
    for row in failed:
        source = load_projected_source(library, str(row.get("item_id") or "")) if row.get("item_id") else {}
        bucket, action = failure_bucket(row, source)
        lines.append(
            "| "
            + " | ".join(
                str(value).replace("|", "\\|")
                for value in [
                    row.get("label", ""),
                    f"`{row.get('item_id')}`" if row.get("item_id") else "missing",
                    row.get("verdict", ""),
                    bucket,
                    action,
                ]
            )
            + " |"
        )
    return "\n".join(lines) + "\n"


def render_subagent_task(batch_id: str, batch_dir: Path, input_path: Path, library: Path) -> str:
    return "\n".join(
        [
            f"# Subagent Task - {batch_id}",
            "",
            "## Mission",
            "",
            "Run the full-platform content-intake regression batch and report honest capture readiness.",
            "",
            "## Inputs",
            "",
            f"- Library: `{library}`",
            f"- Normalized input: `{batch_dir / 'input.json'}`",
            f"- Original input: `{input_path}`",
            "",
            "## Required Checks",
            "",
            "- Every case must have a material card or an explicit missing/failure row.",
            "- Articles need substantial clean text evidence.",
            "- Videos need transcript/audio evidence and sampled visual storyboard.",
            "- Keyframes and OCR should be present when available.",
            "- User intent must be preserved as `user_signal`.",
            "- Failures must be bucketed into recording import, auth/helper, browser export, or investigation.",
            "",
            "## Outputs",
            "",
            f"- Batch report: `{batch_dir / 'report.md'}`",
            f"- Matrix: `{batch_dir / 'matrix.md'}`",
            f"- Failure queue: `{batch_dir / 'failures.md'}`",
            "",
        ]
    )


def write_test_batch_report(
    batch_id: str,
    library: Path,
    batch_dir: Path,
    normalized_cases: list[dict[str, str]],
    rows: list[dict[str, Any]],
    action_results: list[dict[str, Any]],
) -> Path:
    verdict_counts: dict[str, int] = {}
    for row in rows:
        verdict_counts[row["verdict"]] = verdict_counts.get(row["verdict"], 0) + 1
    lines = [
        f"# Content Intake Test Batch {batch_id}",
        "",
        f"Generated: {utc_now()}",
        f"Library: `{library}`",
        f"Batch directory: `{batch_dir}`",
        "",
        "## Summary",
        "",
    ]
    for verdict in ["usable", "partial", "incomplete", "missing"]:
        lines.append(f"- `{verdict}`: {verdict_counts.get(verdict, 0)}")
    lines.extend(["", "## Cases", "", "| Label | Platform | Target | Item | Verdict | Actions | Errors |", "|---|---|---|---|---|---|---|"])
    for case, row, result in zip(normalized_cases, rows, action_results):
        lines.append(
            "| "
            + " | ".join(
                str(value).replace("|", "\\|")
                for value in [
                    case.get("label", ""),
                    row.get("platform") or case.get("platform", ""),
                    case.get("url") or case.get("item_id") or "",
                    f"`{row.get('item_id')}`" if row.get("item_id") else "missing",
                    row.get("verdict", ""),
                    ", ".join(result.get("actions") or []) or "none",
                    "; ".join(result.get("errors") or []) or "none",
                ]
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Linked Outputs",
            "",
            f"- Matrix: `{batch_dir / 'matrix.md'}`",
            f"- Failure queue: `{batch_dir / 'failures.md'}`",
            f"- Subagent task: `{batch_dir / 'subagent-task.md'}`",
            f"- Normalized input: `{batch_dir / 'input.json'}`",
            "",
        ]
    )
    report = batch_dir / "report.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    return report


def command_test_batch(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    input_path = Path(args.input).expanduser().resolve() if args.input else library / "config" / "platform-test-cases.json"
    if not input_path.exists():
        raise SystemExit(f"Test batch input not found: {input_path}")
    raw_cases = load_test_batch_cases(input_path)
    normalized_cases = [normalize_test_case(case, index) for index, case in enumerate(raw_cases, 1)]
    if not normalized_cases:
        raise SystemExit(f"No test cases found in input: {input_path}")
    batch_id = args.batch_id or f"test-batch-{today()}-{sha256_text(str(input_path) + utc_now(), 6)}"
    batch_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else library / "queues" / "test-batches" / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    (batch_dir / "input.json").write_text(json.dumps(normalized_cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    action_results: list[dict[str, Any]] = []
    for case in normalized_cases:
        action_results.append(run_case_capture(library, case, args))

    rows: list[dict[str, Any]] = []
    for case, result in zip(normalized_cases, action_results):
        target = result.get("item_id") or testcase_target(case)
        item_id = resolve_case_item_id(library, str(target)) if target else ""
        source = load_projected_source(library, item_id) if item_id else {}
        facts = source.get("content_facts") or {}
        evaluation = evaluate_capture_source(source, library=library, strict=bool(args.strict))
        rows.append(
            {
                "label": case.get("label", ""),
                "target": target,
                "item_id": item_id,
                "platform": facts.get("platform") or case.get("platform") or detect_platform(str(case.get("url") or "")),
                "content_type": facts.get("content_type", ""),
                **evaluation,
            }
        )

    matrix_path = write_capture_test_report(library, rows, str(batch_dir / "matrix.md"))
    failures_path = batch_dir / "failures.md"
    failures_path.write_text(render_failure_queue(rows, library), encoding="utf-8")
    subagent_path = batch_dir / "subagent-task.md"
    subagent_path.write_text(render_subagent_task(batch_id, batch_dir, input_path, library), encoding="utf-8")
    report_path = write_test_batch_report(batch_id, library, batch_dir, normalized_cases, rows, action_results)
    append_event(
        library,
        "test_batch_run",
        "",
        "",
        "",
        {
            "batch_id": batch_id,
            "mode": args.mode,
            "input": str(input_path),
            "batch_dir": relpath(batch_dir, library) if batch_dir.is_relative_to(library) else str(batch_dir),
            "report": relpath(report_path, library) if report_path.is_relative_to(library) else str(report_path),
            "matrix": relpath(matrix_path, library) if matrix_path.is_relative_to(library) else str(matrix_path),
            "failures": relpath(failures_path, library) if failures_path.is_relative_to(library) else str(failures_path),
            "rows": rows,
        },
    )
    rebuild_index(library)
    print(f"Test batch: {batch_id}")
    print(f"Report: {report_path}")
    print(f"Matrix: {matrix_path}")
    print(f"Failures: {failures_path}")
    if args.strict and any(row["verdict"] != "usable" for row in rows):
        raise SystemExit(1)


def resolve_case_item_id(library: Path, target: str) -> str:
    target = target.strip()
    if not target:
        return ""
    if re.match(r"^[a-z0-9-]+-\d{4}-\d{2}-\d{2}-[0-9a-f]{8}$", target):
        return target
    events = load_events(library)
    if re.match(r"^[a-z][a-z0-9+.-]*://", target):
        try:
            canonical = canonicalize_url(target)
        except Exception:
            canonical = target
        source_key = source_key_for_url(canonical) or source_key_for_url(target)
        url_hash = sha256_text(canonical, 16)
        return item_by_source_key(events, source_key) or item_by_url_hash(events, url_hash)
    return target


def load_projected_source(library: Path, item_id: str) -> dict[str, Any]:
    candidates: list[tuple[str, float, dict[str, Any]]] = []
    for source_path in sorted((library / "items").glob(f"**/{item_id}/source.json")):
        try:
            source = json.loads(source_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        generated = str(source.get("projection_generated_at") or "")
        try:
            mtime = source_path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((generated, mtime, source))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def evaluate_capture_source(
    source: dict[str, Any],
    *,
    library: Path | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    if not source:
        return {"verdict": "missing", "reason": "No projected source.json found.", "next_step": "Capture this URL or rebuild projections."}
    facts = source.get("content_facts") or {}
    verification_config = {"capability_profile": source.get("capability_profile") or DEFAULT_CAPABILITY_PROFILE}
    semantic_vision = capability_profile_allows_semantic_vision(verification_config)
    completed_roles = {str(role) for role in (source.get("analysis_completed_roles") or [])}
    status = source.get("status") or ""
    content_type = str(facts.get("content_type") or "")
    evidence_quality = str(facts.get("evidence_quality") or "")
    completeness = str(facts.get("capture_completeness") or "")
    text_chars = int(facts.get("text_chars") or 0)
    asset_count = int(facts.get("asset_count") or 0)
    image_count = int(facts.get("image_count") or 0)
    image_ocr_status = str(facts.get("image_ocr_status") or "")
    image_ocr_text_chars = int(facts.get("image_ocr_text_chars") or 0)
    transcript_status = str(facts.get("transcript_status") or "")
    transcript_language = str(facts.get("transcript_language") or "").lower()
    transcript_text_variant = str(facts.get("transcript_text_variant") or "")
    translation_status = str(facts.get("translation_status") or "")
    source_video_path = str(facts.get("visual_source_video_path") or "")
    audio_path = str(facts.get("audio_path") or "")
    visual_frame_status = str(facts.get("visual_frame_status") or "")
    frame_ocr_status = str(facts.get("frame_ocr_status") or "")
    storyboard_status = str(facts.get("visual_storyboard_status") or "")
    visual_coverage_status = str(facts.get("visual_coverage_status") or "")
    yt_dlp_error = str(facts.get("yt_dlp_error") or "")
    latest_failure_error = str(facts.get("latest_failure_error") or "")
    latest_failure_f2_status = str(facts.get("latest_failure_f2_status") or "")
    access_challenge = str(facts.get("access_challenge") or "")
    if status == "failed":
        return {"verdict": "incomplete", "reason": "Capture failed event is the latest projection.", "next_step": "Resolve the recorded capture error and retry."}
    if access_challenge or evidence_quality.startswith("access_challenge"):
        return {"verdict": "incomplete", "reason": f"Access challenge detected: {access_challenge or evidence_quality}.", "next_step": "Use an authorized session, accessible mirror, or manual export."}
    if latest_failure_f2_status:
        return {
            "verdict": "incomplete",
            "reason": f"Latest F2 fallback failed: {latest_failure_f2_status}. {latest_failure_error}".strip(),
            "next_step": "Configure a Douyin Network Cookie header with douyin-save-cookie-header, then rerun douyin-run-f2.",
        }
    if yt_dlp_error:
        return {"verdict": "incomplete", "reason": f"Video extractor failed: {yt_dlp_error}", "next_step": "Configure cookies/login or provide an authorized local recording."}
    if evidence_quality in {"thin_html_or_landing_page", "video_metadata_unavailable"} or completeness in {"metadata_or_landing_page_only", "public_page_plus_ytdlp_error"}:
        return {"verdict": "incomplete", "reason": f"Evidence is too thin: {evidence_quality}/{completeness}.", "next_step": "Retry with platform auth or manual media/text evidence."}
    if evidence_quality == "generic_full_page_unverified" or completeness == "full_page_text_boundary_unverified":
        return {
            "verdict": "partial",
            "reason": "Visible page text was saved, but no reliable article-body boundary was found.",
            "next_step": "Import a browser-visible article export or confirm the body boundary before formal reuse.",
        }
    if strict:
        required_roles = required_analysis_roles(
            {"content_type": content_type, "image_count": int(facts.get("image_count") or 0)},
            verification_config,
        )
        missing_roles = sorted(required_roles - completed_roles)
        if source.get("analysis_status") != "completed" or missing_roles:
            return {
                "verdict": "partial",
                "reason": "Strict verification requires completed grounded analysis roles: " + ", ".join(missing_roles or sorted(required_roles)) + ".",
                "next_step": "Complete text, visual when applicable, and final review analysis before strict reuse.",
            }
    if content_type == "video":
        has_transcript = transcript_status == "saved" or "youtube_transcript" in completeness or "asr_transcript" in completeness
        has_visual_artifacts = visual_frame_status == "saved" and storyboard_status == "saved"
        has_visual = has_visual_artifacts and visual_coverage_status == "complete"
        has_ocr = frame_ocr_status == "saved"
        if has_transcript and is_english_language(transcript_language) and translation_status != "saved":
            return {
                "verdict": "partial",
                "reason": "English transcript is saved, but the aligned Simplified Chinese translation is pending.",
                "next_step": "Configure the translation route and normalize the transcript again.",
            }
        if has_transcript and is_chinese_language(transcript_language) and transcript_text_variant != "simplified_chinese":
            return {
                "verdict": "partial",
                "reason": "Chinese transcript is saved, but Simplified Chinese normalization is pending.",
                "next_step": "Install OpenCC and normalize the transcript again.",
            }
        def saved_file_exists(value: str) -> bool:
            if not value:
                return False
            path = Path(value).expanduser()
            if not path.is_absolute():
                if library is None:
                    return True
                path = library / path
            try:
                return path.is_file() and path.stat().st_size > 0
            except OSError:
                return False

        if has_transcript and has_visual and has_ocr and (
            not source_video_path
            or not audio_path
            or (strict and (not saved_file_exists(source_video_path) or not saved_file_exists(audio_path)))
        ):
            return {
                "verdict": "partial",
                "reason": "Video analysis artifacts exist, but a saved source media or audio file is missing.",
                "next_step": "Capture or import the authorized source video/recording and audio evidence, then rebuild projections.",
            }
        if strict and has_transcript and has_visual:
            frame_count = int(facts.get("visual_frame_count") or 0)
            storyboard_count = int(facts.get("visual_storyboard_frame_count") or 0)
            ocr_frame_count = int(facts.get("frame_ocr_frame_count") or 0)
            ocr_success_count = int(facts.get("frame_ocr_success_count") or 0)
            if (
                frame_count <= 0
                or storyboard_count != frame_count
                or ocr_frame_count != frame_count
                or ocr_success_count != frame_count
            ):
                return {
                    "verdict": "partial",
                    "reason": "Strict video verification found incomplete frame, storyboard, or OCR processing counts.",
                    "next_step": "Reprocess every sampled frame and rebuild the storyboard and OCR evidence.",
                }
        if has_transcript and has_visual and has_ocr:
            if not semantic_vision or "vision" not in completed_roles:
                strict_verdict = "partial" if strict and not semantic_vision else "usable"
                return {
                    "verdict": strict_verdict,
                    "verification_status": "ocr_only",
                    "limitations": [
                        "The selected capability profile has no semantic vision support; transcript and OCR evidence do not support semantic visual claims."
                        if not semantic_vision
                        else "No grounded semantic vision role completed; transcript and OCR evidence do not support semantic visual claims."
                    ],
                    "reason": "Video has transcript, full-duration visual artifacts, and OCR, but cannot satisfy semantic vision verification.",
                    "next_step": "Use transcript and OCR evidence only; this profile cannot produce full semantic video verification.",
                }
            return {
                "verdict": "usable",
                "verification_status": "full",
                "limitations": [],
                "reason": "Video has saved source media/audio, full-duration transcript, full-duration visual coverage, storyboard, and frame OCR.",
                "next_step": "Use source media and evidence IDs for exact quotations and scene claims.",
            }
        if has_visual_artifacts and not has_visual:
            return {
                "verdict": "partial",
                "reason": "Visual artifacts exist, but they do not cover the full duration.",
                "next_step": "Re-extract periodic, first/end, and scene-change frames across the full duration.",
            }
        if has_transcript or has_visual_artifacts:
            return {"verdict": "partial", "reason": "Video evidence is missing transcript, full-duration visual coverage, or frame OCR.", "next_step": "Add the missing ASR, full-duration keyframes, storyboard, or OCR evidence."}
        return {"verdict": "incomplete", "reason": "Video lacks transcript/audio and visual-frame evidence.", "next_step": "Retry capture or import a local recording."}
    if content_type == "social-note":
        if text_chars >= 300 and asset_count > 0:
            if image_count > 0 and image_ocr_status != "saved":
                return {
                    "verdict": "partial",
                    "reason": "Social note has ordered local images, but image OCR is not saved.",
                    "next_step": "Enable OCR and rebuild the image evidence before strict visual reuse.",
                }
            document_like_images = image_count >= 2 and image_ocr_text_chars >= max(2000, image_count * 300)
            if strict and document_like_images:
                page_analysis = source.get("analysis", {}).get("page_analysis")
                page_analysis = page_analysis if isinstance(page_analysis, list) else []
                grounded_pages = [
                    entry for entry in page_analysis
                    if isinstance(entry, dict)
                    and isinstance(entry.get("page"), int)
                    and str(entry.get("summary") or "").strip()
                    and isinstance(entry.get("evidence_ids"), list)
                    and entry.get("evidence_ids")
                ]
                page_refs = {
                    str(reference)
                    for entry in grounded_pages
                    for reference in (entry.get("evidence_ids") or [])
                    if reference
                }
                if len(grounded_pages) < image_count or len(page_refs) < image_count:
                    return {
                        "verdict": "partial",
                        "reason": "Document-like image note requires grounded page_analysis for every saved page.",
                        "next_step": "Read every saved paper/PDF page, add one evidence-backed page_analysis entry per page, and rebuild the note.",
                    }
            return {"verdict": "usable", "reason": "Social note has structured text, ordered local assets, and required image OCR.", "next_step": "Verify platform content before citing exact claims."}
        if text_chars >= 80 or asset_count > 0:
            return {"verdict": "partial", "reason": "Social note has some evidence but may miss text or media.", "next_step": "Retry with auth or manual export if needed."}
        return {"verdict": "incomplete", "reason": "Social note evidence is empty or too thin.", "next_step": "Retry with auth or manual export."}
    if text_chars >= 500 or "html_clean_text" in completeness:
        return {"verdict": "usable", "reason": "Article/webpage has substantial clean text evidence.", "next_step": "Verify current facts before reuse."}
    if text_chars >= 80 or asset_count > 0:
        return {"verdict": "partial", "reason": "Article/webpage has limited text or assets.", "next_step": "Retry capture or provide accessible source."}
    return {"verdict": "incomplete", "reason": "No substantial text or media evidence.", "next_step": "Retry capture or provide accessible source."}


def parse_capture_test_cases(args: argparse.Namespace) -> list[dict[str, str]]:
    cases: list[dict[str, str]] = []
    for raw in args.case or []:
        if "=" in raw:
            label, target = raw.split("=", 1)
        else:
            label, target = raw, raw
        cases.append({"label": label.strip() or target.strip(), "target": target.strip()})
    if args.file:
        path = Path(args.file).expanduser()
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            iterable = payload.items()
        elif isinstance(payload, list):
            iterable = []
            for item in payload:
                if isinstance(item, dict):
                    iterable.append((str(item.get("label") or item.get("platform") or item.get("url") or item.get("item_id") or ""), str(item.get("url") or item.get("item_id") or "")))
        else:
            iterable = []
        for label, target in iterable:
            if target:
                cases.append({"label": str(label).strip() or str(target).strip(), "target": str(target).strip()})
    return cases


def write_capture_test_report(library: Path, rows: list[dict[str, Any]], output: str = "") -> Path:
    target = Path(output).expanduser() if output else library / "queues" / f"capture-test-matrix-{today()}-{sha256_text(utc_now(), 6)}.md"
    if not target.is_absolute():
        target = library / target
    target.parent.mkdir(parents=True, exist_ok=True)
    verdict_counts: dict[str, int] = {}
    for row in rows:
        verdict_counts[row["verdict"]] = verdict_counts.get(row["verdict"], 0) + 1
    lines = [
        "# Capture Test Matrix",
        "",
        f"Generated: {utc_now()}",
        f"Library: `{library}`",
        "",
        "## Summary",
        "",
    ]
    for verdict in ["usable", "partial", "incomplete", "missing"]:
        lines.append(f"- `{verdict}`: {verdict_counts.get(verdict, 0)}")
    lines.extend(
        [
            "",
            "## Results",
            "",
            "| Label | Item | Platform | Content Type | Verdict | Reason | Next Step |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for row in rows:
        def cell(value: Any) -> str:
            return str(value).replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")

        lines.append(
            "| "
            + " | ".join(
                cell(value)
                for value in [
                    row.get("label", ""),
                    f"`{row.get('item_id')}`" if row.get("item_id") else "missing",
                    row.get("platform", ""),
                    row.get("content_type", ""),
                    row.get("verdict", ""),
                    row.get("reason", ""),
                    row.get("next_step", ""),
                ]
            )
            + " |"
        )
    target.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    return target


def command_capture_test_matrix(args: argparse.Namespace) -> None:
    library = Path(args.library).expanduser().resolve()
    ensure_library(library)
    cases = parse_capture_test_cases(args)
    if not cases:
        raise SystemExit("Provide at least one --case label=url_or_item_id or --file test-cases.json")
    rows: list[dict[str, Any]] = []
    for case in cases:
        item_id = resolve_case_item_id(library, case["target"])
        source = load_projected_source(library, item_id) if item_id else {}
        facts = source.get("content_facts") or {}
        evaluation = evaluate_capture_source(source, library=library, strict=bool(args.strict))
        rows.append(
            {
                "label": case["label"],
                "target": case["target"],
                "item_id": item_id,
                "platform": facts.get("platform", detect_platform(case["target"])),
                "content_type": facts.get("content_type", ""),
                **evaluation,
            }
        )
    report = write_capture_test_report(library, rows, args.output)
    append_event(
        library,
        "capture_test_report_generated",
        "",
        "",
        "",
        {"report": relpath(report, library) if report.is_relative_to(library) else str(report), "rows": rows},
    )
    if args.strict and any(row["verdict"] not in {"usable"} for row in rows):
        print(f"Capture test matrix failed: {report}")
        raise SystemExit(1)
    print(f"Capture test matrix: {report}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build and reuse an evidence-backed content library.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_library(p: argparse.ArgumentParser) -> None:
        p.add_argument("--library", required=True, help="Content library root directory.")

    def add_optional_library(p: argparse.ArgumentParser) -> None:
        p.add_argument("--library", default="", help=f"Content library root directory. Default: {default_library_path()}")

    def add_setup_options(p: argparse.ArgumentParser) -> None:
        add_optional_library(p)
        p.add_argument(
            "--packages",
            default="",
            help="Comma-separated capability packages: basic-web,china-social,global-video,full-media. Defaults to existing config, or all packages for a new library.",
        )
        p.add_argument(
            "--disable-platform",
            action="append",
            default=[],
            help="Mark a platform disabled by user, e.g. --disable-platform youtube.",
        )
        p.add_argument(
            "--enable-platform",
            action="append",
            default=[],
            help="Re-enable a previously disabled platform.",
        )
        p.add_argument("--skip-network-checks", action="store_true", help="Skip live network probes.")
        p.add_argument(
            "--capability-profile",
            choices=sorted(CAPABILITY_PROFILES),
            default="",
            help="Apply a distribution-specific analysis capability profile.",
        )
        p.add_argument(
            "--cookies-from-browser",
            default="",
            help="Configure yt-dlp to read cookies from a local browser, e.g. chrome, chromium, edge, firefox, or safari. Stores only the source name.",
        )
        p.add_argument(
            "--cookies-file",
            default="",
            help="Configure yt-dlp to use a Netscape-format cookies.txt file. Store the file under library/.secrets/ or another ignored path.",
        )
        p.add_argument("--clear-cookie-auth", action="store_true", help="Clear stored yt-dlp cookie/browser auth configuration.")

    setup_p = sub.add_parser("setup", help="Initialize library and validate platform capture capabilities.")
    add_setup_options(setup_p)
    setup_p.set_defaults(func=command_setup)

    doctor_p = sub.add_parser("doctor", help="Re-check dependencies, network reachability, and platform states.")
    add_setup_options(doctor_p)
    doctor_p.set_defaults(func=command_doctor)

    verify_p = sub.add_parser("verify-platforms", help="Run platform verification and rewrite setup reports.")
    add_setup_options(verify_p)
    verify_p.set_defaults(func=command_verify)

    status_p = sub.add_parser("status", help="Show installed/configured/capture-ready status.")
    add_optional_library(status_p)
    status_p.set_defaults(func=command_status)

    configure_model = sub.add_parser("configure-model", help="Configure a host-agent or OpenAI-compatible model profile without storing secrets in public config.")
    configure_model.add_argument("name", help="Stable local profile name, e.g. deepseek-main.")
    add_optional_library(configure_model)
    configure_model.add_argument("--preset", choices=[*MODEL_PRESETS.keys()], required=True)
    configure_model.add_argument("--model", default="", help="Provider model identifier. Keep configurable because provider model names change.")
    configure_model.add_argument("--base-url", default="", help="Override the preset OpenAI-compatible base URL.")
    configure_model.add_argument("--secret-source", default="none", help="prompt, env:NAME, file:PATH, or none.")
    configure_model.add_argument("--capabilities", default="", help="Comma-separated capabilities: text,vision,structured_output,translation.")
    configure_model.add_argument("--max-input-chars", type=int, default=60000, help="Maximum request characters before evidence-window chunking; also used by live context probes.")
    configure_model.add_argument("--roles", default="", help="Comma-separated routes assigned to this profile: text_analysis,vision_analysis,translation,final_review.")
    configure_model.add_argument("--allow-remote", action="store_true", help="Explicitly allow library evidence to be sent to configured remote model profiles.")
    configure_model.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    configure_model.set_defaults(func=command_configure_model)

    model_status = sub.add_parser("model-status", help="Show model profiles, credentials, routes, and missing capabilities.")
    add_optional_library(model_status)
    model_status.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    model_status.set_defaults(func=command_model_status)

    model_doctor = sub.add_parser("model-doctor", help="Validate a model profile and optionally run live text/vision probes.")
    model_doctor.add_argument("profile")
    add_optional_library(model_doctor)
    model_doctor.add_argument("--live", action="store_true", help="Make a minimal live API call using the configured credential.")
    model_doctor.add_argument("--strict", action="store_true", help="Exit non-zero unless the profile is ready.")
    model_doctor.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    model_doctor.set_defaults(func=command_model_doctor)

    helper_p = sub.add_parser("install-helper", help="Install optional downloader/sniffer helper source checkouts under library.parent/tools.")
    helper_p.add_argument("helper", choices=[*OPTIONAL_HELPERS.keys(), "all"], help="Helper to install.")
    add_library(helper_p)
    helper_p.add_argument("--update", action="store_true", help="Update an existing git checkout with git pull --ff-only.")
    helper_p.add_argument("--skip-network", action="store_true", help="Skip platform network checks when regenerating setup report after install.")
    helper_p.set_defaults(func=command_install_helper)

    init_p = sub.add_parser("init", help="Initialize a content library.")
    add_library(init_p)
    init_p.set_defaults(func=command_init)

    prep_va = sub.add_parser("prepare-video-account", help="Prepare a repeatable user-authorized capture/import plan for a WeChat Video Account link.")
    prep_va.add_argument("url", help="Original WeChat Video Account share URL, e.g. https://weixin.qq.com/sph/...")
    add_library(prep_va)
    prep_va.add_argument("--helper", choices=["wx_channels_download", "res_downloader"], default="wx_channels_download", help="Local helper workflow to prepare.")
    prep_va.add_argument("--output-dir", default="", help="Folder where downloaded/sniffed Video Account evidence should be placed before import.")
    prep_va.add_argument("--note", default="", help="Optional note for the preparation event.")
    prep_va.set_defaults(func=command_prepare_video_account)

    prep_short = sub.add_parser("prepare-short-video", help="Prepare cookie-auth retry and evidence-import workflow for Douyin/TikTok links.")
    prep_short.add_argument("url", help="Original Douyin/TikTok URL.")
    add_library(prep_short)
    prep_short.add_argument("--output-dir", default="", help="Folder where downloaded short-video evidence should be placed before import.")
    prep_short.add_argument("--note", default="", help="Optional note for the preparation event.")
    prep_short.add_argument("--cookies-from-browser", default="", help="Configure yt-dlp to read cookies from a local browser, e.g. chrome.")
    prep_short.add_argument("--cookies-file", default="", help="Configure yt-dlp to use a Netscape-format cookies.txt file.")
    prep_short.add_argument("--clear-cookie-auth", action="store_true", help="Clear stored yt-dlp cookie/browser auth configuration before preparing.")
    prep_short.set_defaults(func=command_prepare_short_video)

    douyin_doctor = sub.add_parser("douyin-doctor", help="Diagnose Douyin cookie/helper readiness and generate a fixed recovery report.")
    douyin_doctor.add_argument("url", help="Original Douyin URL.")
    add_library(douyin_doctor)
    douyin_doctor.add_argument("--browser", default="chrome", help="Browser profile family to inspect for cookie names: chrome, edge, brave, or chromium.")
    douyin_doctor.add_argument("--output", default="", help="Optional report path. Defaults to library/queues/douyin-doctor-*.md.")
    douyin_doctor.add_argument("--output-dir", default="", help="Folder where downloaded Douyin helper evidence should be placed before import.")
    douyin_doctor.add_argument("--note", default="", help="Optional note for the diagnostic event.")
    douyin_doctor.add_argument("--cookies-from-browser", default="", help="Configure yt-dlp to read cookies from a local browser/profile, e.g. chrome:Default.")
    douyin_doctor.add_argument("--cookies-file", default="", help="Configure yt-dlp to use a Netscape-format cookies.txt file.")
    douyin_doctor.add_argument("--clear-cookie-auth", action="store_true", help="Clear stored yt-dlp cookie/browser auth configuration before diagnosis.")
    douyin_doctor.add_argument("--skip-cookie-name-check", action="store_true", help="Do not inspect local browser cookie database names.")
    douyin_doctor.set_defaults(func=command_douyin_doctor)

    douyin_f2 = sub.add_parser("douyin-run-f2", help="Run F2 as the Douyin fallback and import its output into the original material item.")
    douyin_f2.add_argument("url", help="Original Douyin URL.")
    add_library(douyin_f2)
    douyin_f2.add_argument("--output-dir", default="", help="Folder where F2 should write downloaded evidence before import.")
    douyin_f2.add_argument("--title", default="", help="Optional title override for the imported evidence.")
    douyin_f2.add_argument("--note", default="", help="Optional user signal explaining this F2 retry.")
    douyin_f2.add_argument("--cookies-from-browser", default="", help="Export Douyin cookies from a local browser/profile, e.g. chrome:Default.")
    douyin_f2.add_argument("--cookies-file", default="", help="Use a Netscape-format cookies.txt file as the Douyin cookie source.")
    douyin_f2.add_argument("--clear-cookie-auth", action="store_true", help="Clear stored yt-dlp/F2 cookie auth configuration before running.")
    douyin_f2.add_argument("--timeout", type=int, default=600, help="F2 command timeout in seconds.")
    douyin_f2.add_argument("--max-assets", type=int, default=12, help="Maximum sidecar/image assets to keep during evidence import.")
    douyin_f2.set_defaults(func=command_douyin_run_f2)

    douyin_cookie = sub.add_parser("douyin-save-cookie-header", help="Store a user-authorized Douyin Network Cookie header under library/.secrets for F2 fallback capture.")
    add_library(douyin_cookie)
    douyin_cookie.add_argument("--cookie-header-file", default="", help="Text file containing a copied Douyin request Cookie header.")
    douyin_cookie.add_argument("--from-stdin", action="store_true", help="Read the Douyin Cookie header from stdin instead of a file.")
    douyin_cookie.add_argument("--output", default="", help="Optional secret output file. Defaults to library/.secrets/douyin-cookie-header.txt.")
    douyin_cookie.add_argument("--note", default="", help="Optional note for the configuration event.")
    douyin_cookie.set_defaults(func=command_douyin_save_cookie_header)

    douyin_helper = sub.add_parser("douyin-configure-helper", help="Export authorized Douyin cookies and prepare a DouK/TikTokDownloader run packet.")
    douyin_helper.add_argument("url", help="Original Douyin URL.")
    add_library(douyin_helper)
    douyin_helper.add_argument("--output-dir", default="", help="Folder where DouK/TikTokDownloader should write downloaded evidence before import.")
    douyin_helper.add_argument("--note", default="", help="Optional note for the helper configuration event.")
    douyin_helper.add_argument("--cookies-from-browser", default="", help="Export Douyin cookies from a local browser/profile, e.g. chrome:Default.")
    douyin_helper.add_argument("--cookies-file", default="", help="Use a Netscape-format cookies.txt file as the Douyin cookie source.")
    douyin_helper.add_argument("--output-cookie-file", default="", help="Optional filtered Douyin cookies.txt output path. Defaults to library/.secrets/.")
    douyin_helper.add_argument("--no-write-douk-settings", action="store_true", help="Create the packet without writing Cookie into DouK settings.json.")
    douyin_helper.set_defaults(func=command_douyin_configure_helper)

    prep_web = sub.add_parser("prepare-web-article", help="Prepare browser-visible article export/import workflow for blocked webpages.")
    prep_web.add_argument("url", help="Original article/webpage URL.")
    add_library(prep_web)
    prep_web.add_argument("--output-dir", default="", help="Folder where browser-visible article HTML/text should be placed before import.")
    prep_web.add_argument("--note", default="", help="Optional note for the preparation event.")
    prep_web.set_defaults(func=command_prepare_web_article)

    cap = sub.add_parser("capture-content", help="Capture evidence for a URL or local HTML file.")
    cap.add_argument("url")
    add_library(cap)
    cap.add_argument("--note", default="", help="Optional user signal explaining why this material matters.")
    cap.add_argument("--refresh", action="store_true", help="Refresh an existing item and create a new evidence version.")
    cap.add_argument("--max-assets", type=int, default=12, help="Maximum image assets to download for lightweight evidence.")
    cap.add_argument(
        "--cookies-from-browser",
        default="",
        help="For this and future captures, configure yt-dlp to read cookies from a local browser, e.g. chrome.",
    )
    cap.add_argument(
        "--cookies-file",
        default="",
        help="For this and future captures, configure yt-dlp to use a Netscape-format cookies.txt file.",
    )
    cap.add_argument("--clear-cookie-auth", action="store_true", help="Clear stored yt-dlp cookie/browser auth configuration before capture.")
    cap.set_defaults(func=command_capture)

    intake = sub.add_parser("intake", help="Capture, verify, and route analysis for one URL through a stable JSON-compatible interface.")
    intake.add_argument("source")
    add_library(intake)
    intake.add_argument("--note", default="", help="Optional user signal explaining why this material matters.")
    intake.add_argument("--attachment", default="", help="Optional authorized local media file, used for assisted-ready platforms such as Video Account.")
    intake.add_argument("--route", default="", help="Optional text-analysis model profile override for this intake only.")
    intake.add_argument("--refresh", action="store_true", help="Refresh an existing item and create a new evidence version.")
    intake.add_argument("--max-assets", type=int, default=12)
    intake.add_argument("--json", action="store_true", help="Print machine-readable JSON only.")
    intake.set_defaults(func=command_intake)

    attach = sub.add_parser("attach-media", help="Attach a user-authorized local audio/video file as a new evidence version for an existing URL or item.")
    attach.add_argument("target", help="Original source URL or existing item_id to attach media evidence to.")
    attach.add_argument("media_path", help="Local audio/video file path.")
    add_library(attach)
    attach.add_argument("--note", default="", help="Optional user signal explaining the attached media.")
    attach.add_argument("--max-assets", type=int, default=12, help="Reserved for future media attachment assets.")
    attach.set_defaults(func=command_attach_media)

    imp = sub.add_parser("import-evidence", help="Import a user-authorized downloader/sniffer output file or folder into an existing URL/item.")
    imp.add_argument("target", help="Original source URL or existing item_id to import evidence into.")
    imp.add_argument("evidence_path", help="Local media file, transcript file, or downloader output folder.")
    add_library(imp)
    imp.add_argument("--note", default="", help="Optional user signal explaining the imported evidence.")
    imp.add_argument("--platform", default="", help="Optional platform override, e.g. wechat-video-account.")
    imp.add_argument("--title", default="", help="Optional title override for imported evidence.")
    imp.add_argument("--max-assets", type=int, default=12, help="Maximum lightweight sidecar assets to preserve.")
    imp.set_defaults(func=command_import_evidence)

    promote = sub.add_parser("promote-version", help="Promote a previous capture evidence version to the current projected version.")
    promote.add_argument("item_id")
    promote.add_argument("version", type=int)
    add_library(promote)
    promote.add_argument("--note", default="", help="Reason for promoting this previous version.")
    promote.set_defaults(func=command_promote_version)

    ana = sub.add_parser("analyze-content", help="Generate local heuristic analysis for a captured item.")
    ana.add_argument("item_id")
    add_library(ana)
    ana.set_defaults(func=command_analyze)

    prepare_analysis = sub.add_parser("prepare-analysis", help="Create a model-neutral, evidence-grounded analysis request packet.")
    prepare_analysis.add_argument("item_id")
    add_library(prepare_analysis)
    prepare_analysis.add_argument("--role", choices=["text", "vision", "review"], required=True)
    prepare_analysis.add_argument("--json", action="store_true", help="Print the full request packet as JSON.")
    prepare_analysis.set_defaults(func=command_prepare_analysis)

    commit_analysis = sub.add_parser("commit-analysis", help="Validate evidence references and commit a model analysis result.")
    commit_analysis.add_argument("item_id")
    add_library(commit_analysis)
    commit_analysis.add_argument("--role", choices=["text", "vision", "review"], required=True)
    commit_analysis.add_argument("--file", required=True, help="JSON analysis result file. Optional _model metadata is sanitized before storage.")
    commit_analysis.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    commit_analysis.set_defaults(func=command_commit_analysis)

    verify_item = sub.add_parser("verify-item", help="Evaluate one item or URL against its platform evidence contract.")
    verify_item.add_argument("target", help="Existing item id or source URL.")
    add_library(verify_item)
    verify_item.add_argument("--strict", action="store_true", help="Exit non-zero unless the item is usable.")
    verify_item.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    verify_item.set_defaults(func=command_verify_item)

    normalize_transcript = sub.add_parser(
        "normalize-transcript",
        help="Rebuild an existing transcript as Simplified Chinese or English plus Simplified Chinese.",
    )
    normalize_transcript.add_argument("item_id")
    add_library(normalize_transcript)
    normalize_transcript.set_defaults(func=command_normalize_transcript)

    search = sub.add_parser("search-content", help="Search local content library.")
    search.add_argument("query")
    add_library(search)
    search.add_argument("--limit", type=int, default=8)
    search.set_defaults(func=command_search)

    reuse = sub.add_parser("reuse-content", help="Search and produce task-oriented reuse guidance.")
    reuse.add_argument("topic")
    add_library(reuse)
    reuse.add_argument("--limit", type=int, default=6)
    reuse.set_defaults(func=command_reuse)

    weekly = sub.add_parser("weekly-review", help="Rebuild README, interest model, and weekly review projections.")
    add_library(weekly)
    weekly.set_defaults(func=command_weekly)

    rec = sub.add_parser("recommend-next", help="Generate recommendation seeds from repeated local signals.")
    rec.add_argument("direction")
    add_library(rec)
    rec.add_argument("--limit", type=int, default=8)
    rec.set_defaults(func=command_recommend)

    rej = sub.add_parser("reject-preference", help="Reject or correct a preference hypothesis.")
    rej.add_argument("preference_id")
    add_library(rej)
    rej.add_argument("--reason", default="")
    rej.set_defaults(func=command_reject)

    feedback = sub.add_parser("add-feedback", help="Record feedback on a material.")
    feedback.add_argument("item_id")
    add_library(feedback)
    feedback.add_argument("--feedback", required=True)
    feedback.set_defaults(func=command_feedback)

    template = sub.add_parser("generate-test-template", help="Generate a JSON or Markdown input template for full-platform regression batches.")
    add_library(template)
    template.add_argument("--format", choices=["md", "json"], default="md", help="Template output format.")
    template.add_argument("--output", default="", help="Optional output path. Defaults to library/queues/test-batch-template-YYYY-MM-DD.<format>.")
    template.set_defaults(func=command_generate_test_template)

    batch = sub.add_parser("test-batch", help="Run a full-platform regression batch from a Markdown or JSON link list.")
    add_library(batch)
    batch.add_argument("--input", default="", help="Markdown or JSON test list. Defaults to library/config/platform-test-cases.json.")
    batch.add_argument("--mode", choices=["full-regression"], default="full-regression", help="Batch mode.")
    batch.add_argument("--batch-id", default="", help="Optional stable batch id.")
    batch.add_argument("--output-dir", default="", help="Optional output directory. Defaults to library/queues/test-batches/<batch-id>.")
    batch.add_argument("--skip-capture", action="store_true", help="Only evaluate existing items; do not run capture/import/attach actions.")
    batch.add_argument("--refresh", action="store_true", help="Refresh URL captures and create new evidence versions.")
    batch.add_argument("--analyze", action=argparse.BooleanOptionalAction, default=True, help="Run local analysis after successful item resolution.")
    batch.add_argument("--strict", action="store_true", help="Exit non-zero when any case is not usable.")
    batch.add_argument("--max-assets", type=int, default=12, help="Maximum lightweight assets to preserve per capture/import.")
    batch.add_argument("--cookies-from-browser", default="", help="Configure yt-dlp browser cookie source for this batch, e.g. chrome.")
    batch.add_argument("--cookies-file", default="", help="Configure yt-dlp cookies.txt source for this batch.")
    batch.set_defaults(func=command_test_batch)

    matrix = sub.add_parser("capture-test-matrix", help="Audit existing captured items against platform evidence requirements.")
    add_library(matrix)
    matrix.add_argument(
        "--case",
        action="append",
        default=[],
        help="Test case in label=url_or_item_id format. Can be repeated.",
    )
    matrix.add_argument(
        "--file",
        "--cases-file",
        dest="file",
        default="",
        help="Optional JSON file with test cases as a mapping or list.",
    )
    matrix.add_argument("--output", default="", help="Optional report path. Defaults to library/queues/capture-test-matrix-*.md.")
    matrix.add_argument("--strict", action="store_true", help="Exit non-zero if any case is not usable.")
    matrix.set_defaults(func=command_capture_test_matrix)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

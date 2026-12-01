#!/usr/bin/env python3
"""Extract source content into a portable, analysis-free JSON contract."""

from __future__ import annotations

import argparse
import html
from datetime import datetime, timezone
import json
import mimetypes
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

from search_providers import extract_urls
from content_intake import normalize_xhs_source_url


SCRIPT_ROOT = Path(__file__).resolve().parent
LEGACY_CLI = SCRIPT_ROOT / "content_intake_cli.py"
MIN_USEFUL_TEXT_CHARS = 180
MAX_DECORATIVE_SVG_BYTES = 5 * 1024
PROVIDER_ERROR_PAGE_MARKERS = (
    "sorry, this page isn't available right now",
    "page isn't available",
    "page not found",
    "log in - rednote",
    "join rednote and connect",
    "security verification",
    "error_code=300031",
    "verifymsg=",
    "页面不存在",
    "页面不见了",
    "请打开小红书app扫码查看",
    "验证页面加载异常",
)
MOJIBAKE_MARKERS = (
    "\ufffd",
    "Ã",
    "Â",
    "â€",
    "ðŸ",
    "å°",
    "å�",
    "çº",
    "ä¹",
    "ä½",
    "è®",
    "é¡",
    "æœ",
    "çš",
    "ä¸",
    "è¿",
    "æ–",
    "ç½",
)
SENSITIVE_PROVIDER_QUERY_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "session",
    "signature",
    "token",
    "xsec_token",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def safe_read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def absolute_from_library(library: Path, value: str) -> Path | None:
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else library / path


def newest_source_json(library: Path) -> Path | None:
    paths = list((library / "items").glob("**/source.json"))
    return max(paths, key=lambda path: path.stat().st_mtime) if paths else None


def run_core_capture(source: str, library: Path, max_assets: int) -> tuple[dict[str, Any], list[str]]:
    command = [
        sys.executable,
        str(LEGACY_CLI),
        "capture-content",
        source,
        "--library",
        str(library),
        "--max-assets",
        str(max_assets),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=900)
    errors: list[str] = []

    def append_process_output(label: str, value: str) -> None:
        message = value.strip()
        if message:
            errors.append(f"{label}: {message[-800:]}")

    if result.returncode != 0:
        append_process_output("Core capture stderr", result.stderr)
        append_process_output("Core capture stdout", result.stdout)
        if not errors:
            errors.append("Core capture failed without diagnostic output.")
    source_path = newest_source_json(library)
    if not source_path:
        return {}, errors or ["core capture produced no source.json"]
    try:
        source_json = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, [*errors, f"invalid source.json: {exc}"]
    if source_json.get("status") == "failed":
        facts = source_json.get("content_facts") or {}
        if facts.get("latest_failure_error"):
            errors.append(str(facts["latest_failure_error"]).strip()[:800])
        if facts.get("latest_failure_next_step"):
            errors.append(f"Next step: {str(facts['latest_failure_next_step']).strip()[:800]}")
        append_process_output("Core capture stderr", result.stderr)
        append_process_output("Core capture stdout", result.stdout)
    return source_json, list(dict.fromkeys(error for error in errors if error))


def copy_attachment(source: Path, target_dir: Path, role: str, index: int) -> dict[str, Any] | None:
    if not source.is_file():
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower() or mimetypes.guess_extension(mimetypes.guess_type(source.name)[0] or "") or ".bin"
    target = target_dir / f"{role}-{index:03d}{suffix}"
    shutil.copy2(source, target)
    return {
        "role": role,
        "path": str(target),
        "filename": target.name,
        "mime_type": mimetypes.guess_type(target.name)[0] or "application/octet-stream",
        "bytes": target.stat().st_size,
    }


def collect_attachments(library: Path, facts: dict[str, Any], output_dir: Path, path_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    attachments: list[dict[str, Any]] = []
    candidates: list[tuple[str, str]] = []
    decorations = set(facts.get("decoration_paths") or [])
    candidates.extend(("decoration" if value in decorations else "image", str(value)) for value in facts.get("image_paths") or [])
    candidates.extend(("frame", str(value)) for value in facts.get("visual_frame_paths") or [])
    for role, field in (
        ("audio", "audio_path"),
        ("video", "visual_source_video_path"),
        ("transcript", "transcript_text_path"),
        ("ocr", "image_ocr_text_path"),
        ("ocr", "frame_ocr_text_path"),
        ("original_html", "original_layout_path"),
    ):
        if facts.get(field):
            candidates.append((role, str(facts[field])))
    seen: set[str] = set()
    for index, (role, value) in enumerate(candidates, start=1):
        source = absolute_from_library(library, value)
        if not source or str(source) in seen:
            continue
        seen.add(str(source))
        try:
            is_decorative_svg = (
                mimetypes.guess_type(source.name)[0] == "image/svg+xml"
                and source.stat().st_size < MAX_DECORATIVE_SVG_BYTES
            )
        except OSError:
            is_decorative_svg = False
        if is_decorative_svg:
            continue
        copied = copy_attachment(source, output_dir / "attachments", role, index)
        if copied:
            attachments.append(copied)
            if path_map is not None:
                path_map[value] = "attachments/" + copied["filename"]
    return attachments


def raw_text_from_facts(library: Path, facts: dict[str, Any]) -> str:
    raw_path = absolute_from_library(library, str(facts.get("raw_text_path") or ""))
    return safe_read(raw_path) if raw_path else ""


def transcript_from_facts(library: Path, facts: dict[str, Any]) -> str:
    transcript_path = absolute_from_library(library, str(facts.get("transcript_text_path") or ""))
    return safe_read(transcript_path) if transcript_path else ""


def source_is_remote_url(source: str) -> bool:
    return urlparse(source).scheme.lower() in {"http", "https"}


def provider_safe_source(source: str) -> tuple[str, list[str]]:
    """Remove credential-like query values before third-party fallback."""
    source = normalize_xhs_source_url(source)
    parsed = urlsplit(source)
    if parsed.scheme.lower() not in {"http", "https"}:
        return source, []
    kept: list[tuple[str, str]] = []
    removed: list[str] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() in SENSITIVE_PROVIDER_QUERY_KEYS:
            removed.append(key)
        else:
            kept.append((key, value))
    if not removed:
        return source, []
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(kept), parsed.fragment)), removed


def mojibake_score(value: str) -> int:
    return sum(value.count(marker) for marker in MOJIBAKE_MARKERS)


def repair_provider_mojibake(value: str) -> str:
    """Repair the common UTF-8-as-Latin-1 failure when it is fully reversible."""
    original = value.replace("\x00", "").strip()
    candidates = [original]
    for encoding in ("latin-1", "cp1252"):
        try:
            candidates.append(original.encode(encoding).decode("utf-8"))
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return min(candidates, key=lambda candidate: (mojibake_score(candidate), candidate.count("\ufffd")))


def clean_provider_content(value: str) -> str:
    return repair_provider_mojibake(value)


def provider_content_rejection_reason(value: str) -> str:
    normalized = re.sub(r"\s+", " ", value).strip().lower()
    if not normalized:
        return "Provider fallback returned empty content."
    if any(marker in normalized for marker in PROVIDER_ERROR_PAGE_MARKERS):
        return "Provider fallback returned an access, verification, or error page; core evidence was preserved."
    score = mojibake_score(value)
    if score >= 3 or value.count("\ufffd") >= 2:
        return "Provider fallback returned corrupted character encoding; core evidence was preserved."
    return ""


def should_try_provider(facts: dict[str, Any], body: str, provider: str) -> bool:
    if provider == "off" or len(body.strip()) >= MIN_USEFUL_TEXT_CHARS:
        return False
    platform = str(facts.get("platform") or "")
    capture_method = str(facts.get("capture_method") or "")
    if platform == "youtube":
        return False
    if capture_method in {"wechat_js_content", "article_html"} and body.strip():
        return False
    if platform == "xiaohongshu" and capture_method in {"xiaohongshu_initial_state", "xhs_downloader"}:
        if str(facts.get("description") or "").strip() or facts.get("image_paths"):
            return False
    return True


def extracted_title(source: str, source_json: dict[str, Any], facts: dict[str, Any], body: str) -> str:
    title = str(facts.get("title") or "").strip()
    if title and title != str(source_json.get("item_id") or ""):
        return title
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    parsed = urlparse(source)
    local_name = Path(parsed.path if parsed.scheme else source).stem
    return local_name or "Untitled"


def extract(source: str, output_dir: Path, provider: str, provider_env_file: str, max_assets: int, schema_version: int = 3) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    library = output_dir / "capture-work"
    source_json, core_errors = run_core_capture(source, library, max_assets)
    facts = source_json.get("content_facts") or {}
    body = raw_text_from_facts(library, facts)
    if str(facts.get("platform") or "") == "xiaohongshu" and str(facts.get("description") or "").strip():
        body = str(facts.get("description") or "").strip()
    if str(facts.get("platform") or "") == "youtube":
        body = str(facts.get("description") or "").strip()
    transcript = transcript_from_facts(library, facts)
    provider_result: dict[str, Any] = {"status": "not_needed", "provider": "core", "errors": []}
    provider_applied = False
    provider_rejection = ""
    provider_safe_url, removed_provider_params = provider_safe_source(source)
    if source_is_remote_url(source) and should_try_provider(facts, body, provider):
        provider_result = extract_urls([provider_safe_url], provider, provider_env_file)
        provider_items = provider_result.get("results") or []
        if provider_items:
            provider_item = provider_items[0]
            provider_body = clean_provider_content(str(provider_item.get("content") or ""))
            provider_rejection = provider_content_rejection_reason(provider_body)
            if not provider_rejection and len(provider_body) > len(body):
                body = provider_body
                provider_applied = True
                facts["title"] = facts.get("title") or provider_item.get("title") or ""
                facts["canonical_url"] = facts.get("canonical_url") or provider_item.get("url") or source
                facts["published_at"] = provider_item.get("published_at") or ""
    path_map: dict[str, str] = {}
    attachments = collect_attachments(library, facts, output_dir, path_map)
    for original, portable in path_map.items():
        body = body.replace(f"(<{original}>)", f"(<{portable}>)")
        body = body.replace('src="' + html.escape(original, quote=True) + '"', 'src="' + portable + '"')
    for attachment in attachments:
        if attachment["role"] == "original_html":
            layout = Path(attachment["path"])
            content = layout.read_text(encoding="utf-8")
            for original, portable in path_map.items():
                content = content.replace('src="' + html.escape(original, quote=True) + '"', 'src="' + Path(portable).name + '"')
            layout.write_text(content, encoding="utf-8")
            attachment["bytes"] = layout.stat().st_size
    limitations = [str(value) for value in source_json.get("limitations") or [] if value]
    is_youtube = str(facts.get("platform") or "") == "youtube"
    if is_youtube and not transcript.strip():
        limitations.append("未取得 YouTube 字幕；当前保存范围仅为视频简介和可获取的附件，不代表视频全文。")
    if is_youtube and "_source_audio" not in str(facts.get("capture_completeness") or ""):
        limitations.append("未下载 YouTube 原视频或音频；可通过原文链接观看。")
    if facts.get("original_layout_path") or facts.get("capture_method") == "wechat_js_content":
        if re.search(r"!\[[^\]]*\]\(<https?://", body):
            limitations.append("部分原文图片未能下载或超过附件数量上限；已在原位保留远程图片链接。")
        if facts.get("embedded_media_count") or "[嵌入视频：" in body or "[嵌入音频：" in body:
            limitations.append("原文嵌入媒体未下载或转写；已在对应位置保留媒体卡片和原文入口。")
    limitations.extend(core_errors)
    limitations.extend(str(value) for value in provider_result.get("errors") or [] if value)
    if provider_rejection:
        limitations.append(provider_rejection)
    if removed_provider_params and provider_result.get("status") != "not_needed":
        limitations.append("Provider fallback used a credential-free URL; sensitive query parameters were not shared.")
    if (
        str(facts.get("platform") or "") == "xiaohongshu"
        and facts.get("image_paths")
        and str(facts.get("image_ocr_status") or "") != "saved"
    ):
        limitations.append("Source text appears primarily in images; OCR was unavailable, so the original images were preserved.")
    if facts.get("missing_asset_count"):
        limitations.append(f"有 {facts['missing_asset_count']} 张图片未下载，原位保留远程链接。")
    body = repair_provider_mojibake(body)
    corrupt_body = body.count("\ufffd") >= 2 or mojibake_score(body) >= max(6, len(body) // 100)
    if corrupt_body:
        limitations.append("正文字符编码损坏，未写入笔记；请提供可正常阅读的原文或导出文件。")
    body_text = body.strip()
    transcript_text = transcript.strip()
    has_useful_body = len(body_text) >= MIN_USEFUL_TEXT_CHARS or (
        bool(body_text) and facts.get("capture_method") in {"wechat_js_content", "article_html", "xiaohongshu_initial_state", "xhs_downloader"}
        and not str(facts.get("evidence_quality") or "").startswith("access_challenge")
    )
    evidence_quality = str(facts.get("evidence_quality") or "")
    if evidence_quality == "thin_html_or_landing_page" and not has_useful_body:
        limitations.append("Only a landing page or metadata was captured; the source content is insufficient.")
    usable_attachments = any(a["role"] not in {"original_html", "decoration"} for a in attachments)
    if is_youtube:
        # A thumbnail or generated metadata labels alone are not video content.
        usable_attachments = any(a["role"] in {"audio", "video", "transcript"} for a in attachments)
    access_blocked = evidence_quality.startswith("access_challenge") and not provider_applied
    if access_blocked:
        limitations.append("网页要求登录或验证，未取得正文，未保存为成功笔记。")
    status = "completed" if not corrupt_body and not access_blocked and (has_useful_body or transcript_text or usable_attachments) else "failed"
    if status == "failed" and evidence_quality != "thin_html_or_landing_page":
        if body_text:
            limitations.append(
                f"Extracted text is too short to be useful ({len(body_text)} characters; minimum {MIN_USEFUL_TEXT_CHARS})."
            )
        else:
            limitations.append("No usable source text, transcript, or attachments were captured.")
    result = {
        "schema_version": schema_version,
        "status": status,
        "source": source,
        "canonical_url": str(facts.get("canonical_url") or source),
        "title": extracted_title(source, source_json, facts, body),
        "author": str(facts.get("author") or ""),
        "description": str(facts.get("description") or ""),
        "published_at": str(facts.get("published_at") or ""),
        "extracted_at": utc_now(),
        "platform": str(facts.get("platform") or "web"),
        "content_type": str(facts.get("content_type") or "unknown"),
        "body_markdown": body,
        "transcript_markdown": transcript,
        "attachments": [a for a in attachments if schema_version >= 3 or a["role"] not in {"decoration", "original_html"}],
        "capture": {
            "method": (
                str(provider_result.get("provider") or "core")
                if provider_applied
                else str(facts.get("capture_method") or "core")
            ),
            "core_status": str(source_json.get("status") or "failed"),
            "provider_status": "rejected" if provider_rejection else str(provider_result.get("status") or "not_needed"),
            "evidence_quality": evidence_quality,
            "completeness": str(facts.get("capture_completeness") or ""),
        },
        "limitations": list(dict.fromkeys(value for value in limitations if value)),
    }
    output_json = output_dir / "extraction.json"
    output_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    result["output_json"] = str(output_json)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extract source content without summarizing or archiving it.")
    parser.add_argument("source", help="Public URL, file URL, or local path supported by the capture core.")
    parser.add_argument("--output-dir", default="", help="Directory for extraction.json and copied attachments.")
    parser.add_argument("--provider", choices=["auto", "anysearch", "tavily", "off"], default="auto")
    parser.add_argument("--provider-env-file", default="", help="Optional env file holding AnySearch/Tavily settings.")
    parser.add_argument("--max-assets", type=int, default=24)
    parser.add_argument("--schema-version", type=int, choices=[2, 3], default=2, help="Version 2 keeps already-running older clients compatible; new clients request version 3 for source-layout attachments.")
    parser.add_argument("--json", action="store_true", help="Print only the JSON result.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    temporary: tempfile.TemporaryDirectory[str] | None = None
    if args.output_dir:
        output_dir = Path(args.output_dir).expanduser().resolve()
    else:
        temporary = tempfile.TemporaryDirectory(prefix="content-extract-")
        output_dir = Path(temporary.name)
    try:
        result = extract(args.source, output_dir, args.provider, args.provider_env_file, args.max_assets, args.schema_version)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "completed" else 1
    finally:
        if temporary is not None:
            temporary.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())

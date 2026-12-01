"""Shared capture-adapter result contract.

Platform-specific fetchers may collect different evidence, but every result is
normalized here before it is committed to the event log.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


PATH_FIELDS = {
    "blob_dir",
    "source_path",
    "raw_text_path",
    "transcript_text_path",
    "transcript_original_path",
    "transcript_json_path",
    "frame_ocr_text_path",
    "frame_ocr_json_path",
    "image_ocr_text_path",
    "image_ocr_json_path",
    "visual_storyboard_path",
    "visual_frame_manifest_path",
}


def normalize_adapter_result(
    evidence: dict[str, Any],
    *,
    platform: str,
    source_url: str,
) -> dict[str, Any]:
    value = dict(evidence)
    value.setdefault("platform", platform)
    value.setdefault("source_url", source_url)
    value.setdefault("canonical_url", source_url)
    value.setdefault("final_url", value.get("canonical_url") or source_url)
    value.setdefault("title", source_url or "Untitled")
    value.setdefault("author", "")
    value.setdefault("content_type", "unknown")
    value.setdefault("assets", [])
    if not isinstance(value.get("assets"), list):
        value["assets"] = []
    value.setdefault("asset_count", len([asset for asset in value["assets"] if isinstance(asset, dict) and asset.get("status") == "saved"]))
    value.setdefault("text_chars", 0)
    value.setdefault("evidence_quality", "unspecified_adapter_evidence")
    value.setdefault("capture_completeness", "unspecified")
    value.setdefault("analysis_status", "pending")
    for field in PATH_FIELDS:
        if isinstance(value.get(field), Path):
            value[field] = value[field].as_posix()
    for field in ("visual_frame_paths", "image_paths"):
        if isinstance(value.get(field), list):
            value[field] = [path.as_posix() if isinstance(path, Path) else str(path) for path in value[field]]
    return value

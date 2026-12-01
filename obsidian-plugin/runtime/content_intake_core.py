"""Evidence indexing and analysis validation for content-intake."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any


def _evidence_id(kind: str, value: str, index: int) -> str:
    digest = hashlib.sha256(f"{kind}\n{index}\n{value}".encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"ev-{kind}-{digest}"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def source_text_without_derived_evidence(text: str) -> str:
    markers = ["\n\nYouTube Transcript:\n", "\n\nASR Transcript:\n", "\n\nFrame OCR:\n"]
    positions = [text.find(marker) for marker in markers if marker in text]
    return text[: min(positions)].rstrip() if positions else text.rstrip()


def build_evidence_index(
    library: Path,
    blob_dir: Path,
    *,
    raw_text_path: str = "",
    transcript_json_path: str = "",
    frame_ocr_json_path: str = "",
    visual_frame_paths: list[str] | None = None,
    visual_frame_timestamp_map: dict[str, float] | None = None,
    image_paths: list[str] | None = None,
    image_ocr_json_path: str = "",
) -> dict[str, Any]:
    evidence: list[dict[str, Any]] = []

    if raw_text_path:
        path = library / raw_text_path
        if path.exists():
            body = source_text_without_derived_evidence(path.read_text(encoding="utf-8", errors="replace"))
            paragraphs = [part.strip() for part in re.split(r"\n{2,}", body) if part.strip()]
            for index, paragraph in enumerate(paragraphs, start=1):
                evidence.append(
                    {
                        "evidence_id": _evidence_id("source", paragraph, index),
                        "kind": "source_text",
                        "path": raw_text_path,
                        "source_order": index,
                        "text": paragraph,
                    }
                )

    if transcript_json_path:
        payload = _read_json(library / transcript_json_path)
        for index, segment in enumerate(payload.get("segments") or [], start=1):
            text = str(segment.get("text") or "").strip()
            if not text:
                continue
            entry = {
                "evidence_id": _evidence_id("transcript", text, index),
                "kind": "transcript_segment",
                "path": transcript_json_path,
                "source_order": index,
                "start": float(segment.get("start") or 0.0),
                "end": float(segment.get("end") or segment.get("start") or 0.0),
                "text": text,
            }
            original_text = str(segment.get("original_text") or "").strip()
            translation = str(segment.get("translation_zh_hans") or "").strip()
            if original_text:
                entry["original_text"] = original_text
            if translation:
                entry["translation_zh_hans"] = translation
            evidence.append(entry)

    ocr_by_frame: dict[str, dict[str, Any]] = {}
    if frame_ocr_json_path:
        payload = _read_json(library / frame_ocr_json_path)
        for index, frame in enumerate(payload.get("frames") or [], start=1):
            frame_path = str(frame.get("frame_path") or "")
            ocr_by_frame[frame_path] = frame
            for text_index, item in enumerate(frame.get("texts") or [], start=1):
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                evidence.append(
                    {
                        "evidence_id": _evidence_id("ocr", f"{frame_path}:{text}", text_index),
                        "kind": "frame_ocr",
                        "path": frame_ocr_json_path,
                        "frame_path": frame_path,
                        "timestamp": frame.get("timestamp"),
                        "text": text,
                        "confidence": item.get("confidence"),
                    }
                )

    for index, frame_path in enumerate(visual_frame_paths or [], start=1):
        frame = ocr_by_frame.get(frame_path) or ocr_by_frame.get(Path(frame_path).name) or {}
        timestamp = (visual_frame_timestamp_map or {}).get(frame_path, frame.get("timestamp"))
        evidence.append(
            {
                "evidence_id": _evidence_id("frame", frame_path, index),
                "kind": "video_frame",
                "path": frame_path,
                "source_order": index,
                "timestamp": timestamp,
            }
        )

    if image_ocr_json_path:
        payload = _read_json(library / image_ocr_json_path)
        for image_index, image in enumerate(payload.get("images") or [], start=1):
            image_path = str(image.get("image_path") or "")
            for text_index, item in enumerate(image.get("texts") or [], start=1):
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                evidence.append(
                    {
                        "evidence_id": _evidence_id("imageocr", f"{image_path}:{text}", text_index),
                        "kind": "image_ocr",
                        "path": image_ocr_json_path,
                        "image_path": image_path,
                        "source_order": image_index,
                        "text": text,
                        "confidence": item.get("confidence"),
                    }
                )

    for index, image_path in enumerate(image_paths or [], start=1):
        evidence.append(
            {
                "evidence_id": _evidence_id("image", image_path, index),
                "kind": "image",
                "path": image_path,
                "source_order": index,
            }
        )

    result = {"schema_version": 1, "evidence": evidence}
    blob_dir.mkdir(parents=True, exist_ok=True)
    (blob_dir / "evidence-index.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return result


def build_content_markdown(item_id: str, source: dict[str, Any], evidence_index: dict[str, Any]) -> str:
    facts = source.get("content_facts") or {}
    entries = evidence_index.get("evidence") or []
    source_entries = sorted(
        (entry for entry in entries if entry.get("kind") == "source_text"),
        key=lambda entry: int(entry.get("source_order") or 0),
    )
    transcript_entries = sorted(
        (entry for entry in entries if entry.get("kind") == "transcript_segment"),
        key=lambda entry: float(entry.get("start") or 0.0),
    )
    frame_entries = sorted(
        (entry for entry in entries if entry.get("kind") == "video_frame"),
        key=lambda entry: int(entry.get("source_order") or 0),
    )
    ocr_entries = sorted(
        (entry for entry in entries if entry.get("kind") == "frame_ocr"),
        key=lambda entry: (float(entry.get("timestamp") or 0.0), str(entry.get("path") or "")),
    )
    image_entries = sorted(
        (entry for entry in entries if entry.get("kind") == "image"),
        key=lambda entry: int(entry.get("source_order") or 0),
    )
    image_ocr_entries = sorted(
        (entry for entry in entries if entry.get("kind") == "image_ocr"),
        key=lambda entry: (int(entry.get("source_order") or 0), str(entry.get("image_path") or "")),
    )
    lines = [
        "---",
        f'item_id: "{item_id}"',
        f'title: {json.dumps(str(facts.get("title") or item_id), ensure_ascii=False)}',
        f'source_url: {json.dumps(str(facts.get("source_url") or facts.get("canonical_url") or ""), ensure_ascii=False)}',
        "projection: content",
        "---",
        "",
        f"# {facts.get('title') or item_id}",
        "",
        "> 本文件是可重建的完整内容投影；原始证据保存在 blobs 目录。",
        "",
        "## 原始正文",
        "",
    ]
    if source_entries:
        for entry in source_entries:
            lines.extend([str(entry.get("text") or ""), "", f"证据：`{entry.get('evidence_id')}`", ""])
    else:
        lines.extend(["pending", ""])
    lines.extend(["## 媒体证据", ""])
    source_media_path = str(facts.get("visual_source_video_path") or "")
    audio_path = str(facts.get("audio_path") or "")
    if source_media_path or audio_path:
        if source_media_path:
            lines.append(f"- 源视频或授权录屏：`{source_media_path}`")
        if audio_path:
            lines.append(f"- 完整音频：`{audio_path}`")
        lines.append("")
    else:
        lines.extend(["pending", ""])
    lines.extend(["## 图片证据", ""])
    if image_entries:
        for entry in image_entries:
            lines.append(f"- 图片 {entry.get('source_order')}: `{entry.get('path')}` (`{entry.get('evidence_id')}`)")
        lines.append("")
    else:
        lines.extend(["pending", ""])
    lines.extend(["## 图片文字 OCR", ""])
    if image_ocr_entries:
        for entry in image_ocr_entries:
            lines.append(f"- `{entry.get('image_path')}`: {entry.get('text')} (`{entry.get('evidence_id')}`)")
        lines.append("")
    else:
        lines.extend(["pending", ""])
    lines.extend(["## 转写", ""])
    if transcript_entries:
        for entry in transcript_entries:
            timestamp = f"[{float(entry.get('start') or 0.0):.2f}-{float(entry.get('end') or 0.0):.2f}]"
            text = str(entry.get("text") or "")
            original_text = str(entry.get("original_text") or "")
            translation = str(entry.get("translation_zh_hans") or "")
            if translation:
                lines.append(f"- {timestamp} English: {original_text or text} (`{entry.get('evidence_id')}`)")
                lines.append(f"  - 简体中文：{translation}")
            elif original_text and original_text != text:
                lines.append(f"- {timestamp} 简体中文：{text} (`{entry.get('evidence_id')}`)")
                lines.append(f"  - 原始转写：{original_text}")
            else:
                lines.append(f"- {timestamp} {text} (`{entry.get('evidence_id')}`)")
        lines.append("")
    else:
        lines.extend(["pending", ""])
    lines.extend(["## 画面证据", ""])
    if frame_entries:
        for entry in frame_entries:
            timestamp = entry.get("timestamp")
            label = f"{float(timestamp):.2f}s" if isinstance(timestamp, (int, float)) else "timestamp pending"
            lines.append(f"- {label}: `{entry.get('path')}` (`{entry.get('evidence_id')}`)")
        lines.append("")
    else:
        lines.extend(["pending", ""])
    lines.extend(["## 画面文字 OCR", ""])
    if ocr_entries:
        for entry in ocr_entries:
            timestamp = entry.get("timestamp")
            label = f"{float(timestamp):.2f}s" if isinstance(timestamp, (int, float)) else str(entry.get("frame_path") or "frame")
            lines.append(f"- {label}: {entry.get('text')} (`{entry.get('evidence_id')}`)")
        lines.append("")
    else:
        lines.extend(["pending", ""])
    return "\n".join(lines).strip() + "\n"


def _collect_reference_ids(value: Any, field_name: str = "") -> list[str]:
    refs: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "claim_evidence_ids" and isinstance(child, dict):
                for reference_lists in child.values():
                    if not isinstance(reference_lists, list):
                        continue
                    for references in reference_lists:
                        if isinstance(references, list):
                            refs.extend(str(reference) for reference in references if reference)
            elif key.endswith("evidence_ids") and isinstance(child, list):
                refs.extend(str(item) for item in child if item)
            else:
                refs.extend(_collect_reference_ids(child, key))
    elif isinstance(value, list):
        for child in value:
            refs.extend(_collect_reference_ids(child, field_name))
    return refs


_REVIEW_PROCESS_PREFIX = re.compile(
    r"^\s*(?:final\s+review|review|审核|复核)\s*(?:[:：-]\s*)?"
    r"(?:通过|确认|结果|结论|passed|approved|confirmed|completed?)",
    flags=re.I,
)
_REVIEW_PROCESS_TAGS = {"review-passed", "reviewed", "审核通过", "复核通过"}


def _review_process_narration_fields(analysis: dict[str, Any]) -> list[str]:
    values: list[tuple[str, str]] = [("summary", str(analysis.get("summary") or ""))]
    for field in ("structure", "reusable_material", "candidate_use_cases", "cautions", "tags"):
        values.extend((f"{field}[{index}]", str(value)) for index, value in enumerate(analysis.get(field) or []))
    for index, unit in enumerate(analysis.get("key_units") or []):
        if isinstance(unit, dict):
            values.append((f"key_units[{index}].text", str(unit.get("text") or "")))
    locations: list[str] = []
    for field, value in values:
        normalized = value.strip().lower()
        if _REVIEW_PROCESS_PREFIX.search(value) or (field.startswith("tags[") and normalized in _REVIEW_PROCESS_TAGS):
            locations.append(field)
    return locations


def validate_analysis_payload(
    analysis: dict[str, Any],
    evidence_index: dict[str, Any],
    *,
    role: str,
    allow_semantic_vision: bool = True,
) -> dict[str, Any]:
    errors: list[str] = []
    if not isinstance(analysis, dict):
        return {"valid": False, "errors": ["analysis must be an object"]}
    evidence_schema_version = evidence_index.get("schema_version")
    if evidence_schema_version is not None and evidence_schema_version != 1:
        errors.append(f"unsupported evidence schema_version: {evidence_schema_version}")
    evidence_entries = [item for item in (evidence_index.get("evidence") or []) if isinstance(item, dict)]
    valid_ids = {str(item.get("evidence_id")) for item in evidence_entries if item.get("evidence_id")}
    evidence_kinds = {str(item.get("evidence_id")): str(item.get("kind") or "") for item in evidence_entries if item.get("evidence_id")}
    allowed_fields = {
        "text": {
            "summary", "summary_evidence_ids", "structure", "key_units", "reusable_material",
            "candidate_use_cases", "cautions", "tags", "claim_evidence_ids",
        },
        "vision": {"visual_summary", "visual_summary_evidence_ids", "timeline", "page_analysis", "cautions"},
        "review": {
            "summary", "summary_evidence_ids", "structure", "key_units", "reusable_material",
            "candidate_use_cases", "cautions", "tags", "visual_summary",
            "visual_summary_evidence_ids", "timeline", "page_analysis", "claim_evidence_ids",
        },
    }
    allowed_evidence_kinds = {
        "text": {"source_text", "transcript_segment", "frame_ocr", "image_ocr"},
        "vision": {"video_frame", "image", "frame_ocr", "image_ocr"},
        "review": {"source_text", "transcript_segment", "video_frame", "image", "frame_ocr", "image_ocr"},
    }
    if role == "review" and not allow_semantic_vision:
        allowed_fields["review"] -= {"visual_summary", "visual_summary_evidence_ids", "timeline", "page_analysis"}
        allowed_evidence_kinds["review"] -= {"video_frame", "image"}
    for key in sorted(set(analysis) - allowed_fields.get(role, set())):
        errors.append(f"unknown analysis field: {key}")
    if role in {"text", "review"}:
        if not str(analysis.get("summary") or "").strip():
            errors.append("summary is required")
        summary_refs = analysis.get("summary_evidence_ids")
        if not isinstance(summary_refs, list):
            errors.append("summary_evidence_ids must be a list")
        elif valid_ids and not summary_refs:
            errors.append("summary_evidence_ids must cite at least one evidence item")
        for key in ("structure", "key_units", "reusable_material", "candidate_use_cases", "cautions", "tags"):
            if not isinstance(analysis.get(key), list):
                errors.append(f"{key} must be a list")
        for key in ("structure", "reusable_material", "candidate_use_cases", "cautions", "tags"):
            for index, value in enumerate(analysis.get(key) or []):
                if not isinstance(value, str):
                    errors.append(f"{key}[{index}] must be a string")
        if isinstance(summary_refs, list):
            for index, reference in enumerate(summary_refs):
                if not isinstance(reference, str):
                    errors.append(f"summary_evidence_ids[{index}] must be a string")
        for index, unit in enumerate(analysis.get("key_units") or []):
            if not isinstance(unit, dict):
                errors.append(f"key_units[{index}] must be an object")
                continue
            if not str(unit.get("text") or "").strip():
                errors.append(f"key_units[{index}].text is required")
            if not isinstance(unit.get("evidence_ids"), list):
                errors.append(f"key_units[{index}].evidence_ids must be a list")
            else:
                if not unit["evidence_ids"]:
                    errors.append(f"key_units[{index}].evidence_ids must cite at least one evidence item")
                for ref_index, reference in enumerate(unit.get("evidence_ids") or []):
                    if not isinstance(reference, str):
                        errors.append(f"key_units[{index}].evidence_ids[{ref_index}] must be a string")
        claim_fields = ("structure", "reusable_material", "candidate_use_cases", "cautions")
        populated_claim_fields = [field for field in claim_fields if analysis.get(field)]
        claim_evidence_ids = analysis.get("claim_evidence_ids")
        if populated_claim_fields and not isinstance(claim_evidence_ids, dict):
            errors.append("claim_evidence_ids is required")
        elif isinstance(claim_evidence_ids, dict):
            for field in claim_fields:
                values = analysis.get(field) or []
                references_by_claim = claim_evidence_ids.get(field)
                if not values and references_by_claim is None:
                    continue
                if not isinstance(references_by_claim, list):
                    errors.append(f"claim_evidence_ids.{field} must be a list")
                    continue
                if len(references_by_claim) != len(values):
                    errors.append(f"claim_evidence_ids.{field} must have one entry per rendered claim")
                    continue
                for index, references in enumerate(references_by_claim):
                    if not isinstance(references, list) or not references:
                        errors.append(f"claim_evidence_ids.{field}[{index}] must cite at least one evidence item")
                        continue
                    for ref_index, reference in enumerate(references):
                        if not isinstance(reference, str):
                            errors.append(f"claim_evidence_ids.{field}[{index}][{ref_index}] must be a string")
        if role == "review":
            for field in _review_process_narration_fields(analysis):
                errors.append(f"review process narration is not allowed in {field}")
    has_visual_evidence = any(
        item.get("kind") in {"video_frame", "image"}
        for item in (evidence_index.get("evidence") or [])
    )
    if role == "vision" or (role == "review" and allow_semantic_vision and has_visual_evidence):
        if not str(analysis.get("visual_summary") or "").strip():
            errors.append("visual_summary is required")
        visual_summary_refs = analysis.get("visual_summary_evidence_ids")
        if not isinstance(visual_summary_refs, list):
            errors.append("visual_summary_evidence_ids must be a list")
        elif valid_ids and not visual_summary_refs:
            errors.append("visual_summary_evidence_ids must cite at least one evidence item")
        if not isinstance(analysis.get("timeline"), list):
            errors.append("timeline must be a list")
        if not isinstance(analysis.get("cautions"), list):
            errors.append("cautions must be a list")
        else:
            for index, value in enumerate(analysis.get("cautions") or []):
                if not isinstance(value, str):
                    errors.append(f"cautions[{index}] must be a string")
        if isinstance(visual_summary_refs, list):
            for index, reference in enumerate(visual_summary_refs):
                if not isinstance(reference, str):
                    errors.append(f"visual_summary_evidence_ids[{index}] must be a string")
        for index, entry in enumerate(analysis.get("timeline") or []):
            if not isinstance(entry, dict):
                errors.append(f"timeline[{index}] must be an object")
                continue
            if not isinstance(entry.get("timestamp"), (int, float)):
                errors.append(f"timeline[{index}].timestamp must be a number")
            if not str(entry.get("description") or "").strip():
                errors.append(f"timeline[{index}].description is required")
            if not isinstance(entry.get("evidence_ids"), list) or not entry.get("evidence_ids"):
                errors.append(f"timeline[{index}].evidence_ids must cite at least one evidence item")
            else:
                for ref_index, reference in enumerate(entry.get("evidence_ids") or []):
                    if not isinstance(reference, str):
                        errors.append(f"timeline[{index}].evidence_ids[{ref_index}] must be a string")
        if "page_analysis" in analysis and not isinstance(analysis.get("page_analysis"), list):
            errors.append("page_analysis must be a list")
        for index, entry in enumerate(analysis.get("page_analysis") or []):
            if not isinstance(entry, dict):
                errors.append(f"page_analysis[{index}] must be an object")
                continue
            page = entry.get("page")
            if not isinstance(page, int) or isinstance(page, bool) or page < 1:
                errors.append(f"page_analysis[{index}].page must be a positive integer")
            if not str(entry.get("title") or "").strip():
                errors.append(f"page_analysis[{index}].title is required")
            if not str(entry.get("summary") or "").strip():
                errors.append(f"page_analysis[{index}].summary is required")
            if not isinstance(entry.get("evidence_ids"), list) or not entry.get("evidence_ids"):
                errors.append(f"page_analysis[{index}].evidence_ids must cite at least one evidence item")
            else:
                for ref_index, reference in enumerate(entry.get("evidence_ids") or []):
                    if not isinstance(reference, str):
                        errors.append(f"page_analysis[{index}].evidence_ids[{ref_index}] must be a string")
    if role not in {"text", "vision", "review"}:
        errors.append(f"unknown analysis role: {role}")
    for reference in sorted(set(_collect_reference_ids(analysis))):
        if reference not in valid_ids:
            errors.append(f"unknown evidence reference: {reference}")
        elif evidence_kinds.get(reference) not in allowed_evidence_kinds.get(role, set()):
            errors.append(f"evidence kind {evidence_kinds.get(reference)} is not allowed for {role}")
    return {"valid": not errors, "errors": errors, "evidence_references": sorted(set(_collect_reference_ids(analysis)))}


def frame_sample_timestamps(duration: float) -> list[float]:
    duration = max(0.0, float(duration))
    if duration == 0:
        return [0.0]
    interval = frame_sample_interval(duration)
    count = int(math.floor(duration / interval))
    timestamps = [round(index * interval, 3) for index in range(count + 1)]
    if not math.isclose(timestamps[-1], duration, abs_tol=0.001):
        timestamps.append(round(duration, 3))
    return timestamps


def frame_sample_interval(duration: float) -> float:
    duration = max(0.0, float(duration))
    return 10.0 if duration <= 600 else 30.0 if duration <= 3600 else 60.0


def visual_coverage_metrics(duration: float, timestamps: list[float]) -> dict[str, Any]:
    duration = max(0.0, float(duration))
    duration_known = duration > 0.0
    cleaned = sorted({max(0.0, min(duration, float(value))) for value in timestamps})
    if not cleaned:
        return {
            "status": "incomplete",
            "duration": duration,
            "duration_known": duration_known,
            "frame_count": 0,
            "covers_start": False,
            "covers_end": False,
            "max_gap": None,
            "required_max_gap": frame_sample_interval(duration),
        }
    covers_start = cleaned[0] <= 1.0
    covers_end = cleaned[-1] >= max(0.0, duration - 1.0)
    gaps = [b - a for a, b in zip(cleaned, cleaned[1:])]
    max_gap = max(gaps) if gaps else 0.0
    required = frame_sample_interval(duration)
    complete = duration_known and covers_start and covers_end and max_gap <= required + 1.0
    return {
        "status": "complete" if complete else "incomplete",
        "duration": duration,
        "duration_known": duration_known,
        "frame_count": len(cleaned),
        "covers_start": covers_start,
        "covers_end": covers_end,
        "max_gap": round(max_gap, 3),
        "required_max_gap": required,
    }

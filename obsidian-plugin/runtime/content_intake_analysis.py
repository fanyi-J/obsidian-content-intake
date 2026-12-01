"""Model-neutral analysis request and merge helpers."""

from __future__ import annotations

import json
from typing import Any


ROLE_EVIDENCE_KINDS = {
    "text": {"source_text", "transcript_segment", "frame_ocr", "image_ocr"},
    "vision": {"video_frame", "image", "frame_ocr", "image_ocr"},
    "review": {"source_text", "transcript_segment", "video_frame", "image", "frame_ocr", "image_ocr"},
}


def evidence_for_role(evidence_index: dict[str, Any], role: str) -> list[dict[str, Any]]:
    if role not in ROLE_EVIDENCE_KINDS:
        raise ValueError(f"Unknown analysis role: {role}")
    allowed = ROLE_EVIDENCE_KINDS[role]
    return [dict(item) for item in (evidence_index.get("evidence") or []) if item.get("kind") in allowed]


def chunk_analysis_request(request: dict[str, Any], *, max_chars: int = 60000) -> list[dict[str, Any]]:
    """Split a request without dropping oversized evidence text."""
    evidence = [dict(item) for item in (request.get("evidence") or [])]
    base = {
        key: value
        for key, value in request.items()
        if key in {"schema_version", "item_id", "role", "content_type"}
    }
    if not evidence:
        return [{**base, "evidence": [], "chunk_index": 1, "chunk_count": 1}]
    max_chars = max(256, int(max_chars))

    def request_size(entries: list[dict[str, Any]]) -> int:
        probe = {**base, "evidence": entries, "chunk_index": 999999, "chunk_count": 999999}
        return len(json.dumps(probe, ensure_ascii=False, sort_keys=True))

    def fragment_entry(entry: dict[str, Any]) -> list[dict[str, Any]]:
        if request_size([entry]) <= max_chars:
            return [entry]
        text_fields = [
            key
            for key in ("text", "original_text", "translation_zh_hans")
            if isinstance(entry.get(key), str) and entry.get(key)
        ]
        if not text_fields:
            raise ValueError("Evidence metadata exceeds max_chars and has no splittable text")
        base_entry = {key: value for key, value in entry.items() if key not in text_fields}
        fragments: list[dict[str, Any]] = []
        for field in text_fields:
            value = str(entry[field])
            offset = 0
            while offset < len(value):
                low, high = offset + 1, len(value)
                best = offset
                while low <= high:
                    middle = (low + high) // 2
                    candidate = {
                        **base_entry,
                        field: value[offset:middle],
                        "fragment_field": field,
                        "fragment_index": 999999,
                        "fragment_count": 999999,
                    }
                    if request_size([candidate]) <= max_chars:
                        best = middle
                        low = middle + 1
                    else:
                        high = middle - 1
                if best == offset:
                    raise ValueError("max_chars is too small for evidence metadata")
                fragments.append(
                    {
                        **base_entry,
                        field: value[offset:best],
                        "fragment_field": field,
                    }
                )
                offset = best
        fragment_count = len(fragments)
        return [
            {**fragment, "fragment_index": index, "fragment_count": fragment_count}
            for index, fragment in enumerate(fragments, start=1)
        ]

    expanded = [fragment for entry in evidence for fragment in fragment_entry(entry)]
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for entry in expanded:
        if current and request_size(current + [entry]) > max_chars:
            groups.append(current)
            current = []
        if request_size([entry]) > max_chars:
            raise ValueError("Fragmented evidence still exceeds max_chars")
        current.append(entry)
    if current:
        groups.append(current)
    count = len(groups)
    chunks = [
        {**base, "evidence": group, "chunk_index": index, "chunk_count": count}
        for index, group in enumerate(groups, start=1)
    ]
    if any(len(json.dumps(chunk, ensure_ascii=False, sort_keys=True)) > max_chars for chunk in chunks):
        raise ValueError("Chunk metadata exceeds max_chars")
    return chunks


def analysis_output_contract(role: str) -> dict[str, Any]:
    if role == "vision":
        return {
            "visual_summary": "string",
            "visual_summary_evidence_ids": ["ev-frame-..."],
            "timeline": [{"timestamp": "number", "description": "string", "evidence_ids": ["ev-..."]}],
            "page_analysis": [
                {"page": "positive integer", "title": "string", "summary": "string", "evidence_ids": ["ev-image-..."]}
            ],
            "cautions": ["string"],
        }
    contract = {
        "summary": "string",
        "summary_evidence_ids": ["ev-..."],
        "structure": ["string"],
        "key_units": [{"text": "string", "evidence_ids": ["ev-..."]}],
        "reusable_material": ["string"],
        "candidate_use_cases": ["string"],
        "cautions": ["string"],
        "tags": ["string"],
    }
    if role == "review":
        contract.update(
            {
                "visual_summary": "string or empty when no visual evidence exists",
                "visual_summary_evidence_ids": ["ev-frame-..."],
                "timeline": [{"timestamp": "number", "description": "string", "evidence_ids": ["ev-..."]}],
                "page_analysis": [
                    {"page": "positive integer", "title": "string", "summary": "string", "evidence_ids": ["ev-image-..."]}
                ],
            }
        )
    return contract


def merge_analysis_event_payloads(events: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    roles: list[str] = []
    metadata: dict[str, Any] = {}
    for event in events:
        if event.get("type") != "analysis_completed":
            continue
        payload = dict(event.get("payload") or {})
        role = str(payload.get("role") or "legacy")
        analysis = payload.get("analysis") if isinstance(payload.get("analysis"), dict) else payload
        if role in {"review", "final_review"}:
            merged = dict(analysis)
        else:
            merged.update(dict(analysis))
        if role not in roles:
            roles.append(role)
        if isinstance(payload.get("model"), dict):
            metadata[role] = dict(payload["model"])
    if merged:
        merged["analysis_roles_completed"] = roles
        merged["model_metadata"] = metadata
    return merged

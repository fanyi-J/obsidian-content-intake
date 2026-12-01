# Extraction Contract

`obsidian-plugin/runtime/extract_content.py` returns one JSON object and writes the same object to `extraction.json`.

Required fields:

- `schema_version`: current contract `3`; request `--schema-version 3`. The CLI defaults to v2 for already-running older clients, omitting the new decoration/layout roles from that legacy result.
- `status`: `completed` or `failed`.
- `source`, `canonical_url`, `title`, `author`, `description`, `published_at`, `extracted_at`.
- `platform`, `content_type`.
- `body_markdown`: extracted source body, never a generated summary.
- `transcript_markdown`: extracted or locally generated transcript when available.
- `attachments`: copied local files with `role`, `path`, `filename`, `mime_type`, and `bytes`.
- `capture`: method, core/provider state, evidence quality, and completeness.
- `limitations`: concrete missing or partial extraction conditions.

Consumers may choose their own presentation. They must not treat extraction metadata or OCR as verified source claims, and must not silently replace the original body with a summary.

Schema changes require a version increment plus updates to the Obsidian plugin's `ExtractResult` interface and contract parser.

## Inline article images

`body_markdown` preserves WeChat DOM order, using `![图片](<attachments/image-001.jpg>)` for downloaded images. These paths are relative to `extraction.json` and match an existing attachment filename. Consumers relocate image references when copying attachments, keep repeated occurrences, and append only images not already referenced in the body. Failed or capped downloads remain remote image references at their source position and produce a limitation. Version 3 retains the prior fields and adds the `decoration` and `original_html` attachment roles. The Obsidian bridge accepts versions 1–3.

For text-rich WeChat articles, automatic OCR is skipped; image-only/short-body articles still attempt OCR. Explicitly requested OCR attachments remain separate machine evidence. For WeChat articles with source text, the Obsidian bridge presents OCR in a collapsed, explicitly unverified callout, never as article prose. Embedded video positions link to the source; this does not mean the video was captured or transcribed.

## Source layout and media (v3)

- `image`/`frame`: visible source content. A saved image has a suffix and MIME type matching its actual bytes.
- `decoration`: confidently identified template artwork. Copy it for the layout attachment, without appending it to the readable note. Small size or aspect ratio alone is insufficient classification evidence.
- `original_html`: inert HTML preserving article inline layout and all downloaded artwork. Its `src` attributes reference filenames in the same attachment directory. When destination filenames change, rewrite these references. It excludes executable scripts, event handlers, and signed video playback URLs.
- Embedded video/audio cards stay at their source position with original metadata and a source-page link. Their capture limits must be reported.
- OCR remains separate machine evidence. Original native source text is not rewritten to repair source-authored typos. Unrecoverable text encoding fails extraction instead of creating a corrupted note.
- Structured short articles are valid source content. A layout-only attachment or decorative image cannot turn empty/failed extraction into success.

The ordinary save path does not invoke a language model, redesign an article, or generate a summary. The original-layout attachment is produced by parsing the source HTML.

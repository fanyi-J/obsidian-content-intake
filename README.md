# Content Intake for Obsidian

Paste a link, save the article as a clean Markdown note, and keep the original wording intact for reading or later AI analysis. [中文说明](README.zh-CN.md)

## Why it works this way

The Obsidian desktop plugin handles the UI, clipboard, note creation, and attachment copying. A separate bundled Python runtime extracts the source and returns a versioned JSON contract (`extraction-contract.md`). Keeping extraction separate from interpretation prevents an AI summary from silently replacing the original text.

```text
URL or local HTML → Python extractor (stdlib-only core) → source Markdown + limitations → Obsidian note
```

- **Source-faithful capture:** Strips recognized page chrome, navigation, and template decoration while keeping original wording, headings, lists, links, and supported inline images in order.
- **Explicit limits:** When capture fails (paywall, sign-in wall, landing page, corrupted encoding), no broken note is saved. When capture is partial (missing images, embedded video not transcribed), limitations are appended under `## Extraction limitations` and highlighted in the completion notice.
- **Original layout attachment:** For supported articles (e.g., WeChat), an optional inert HTML layout attachment preserves visual layout without running page scripts.
- **Shared core note:** The bundled Python runtime shares its core library with a broader personal CLI (which contains unused compatibility modules for other platforms). The Obsidian plugin invokes only the analysis-free source extraction path (`extract_content.py`).

## Install and try it

1. **Requirements:** **Obsidian Desktop 1.5.0+** and **Python 3** (core article extraction uses Python's standard library only — no `pip install` required).
2. **Install plugin files:** Copy the contents of `obsidian-plugin/` into `<Vault>/.obsidian/plugins/content-intake/`, keeping `main.js`, `manifest.json`, `styles.css`, and `runtime/` together. Try it in a test Vault first.
3. **Enable & configure:** In Obsidian → **Settings → Community plugins**, enable **Content Intake**. Open the plugin settings tab:
   - Leave **Extractor path** empty to use the bundled `runtime/extract_content.py`.
   - Confirm **Python executable** (`python3` by default) and **Destination folder** (`Inbox/Extracted`).
   - **Fallback provider** defaults to **Disabled** (no external provider requests or API keys needed).
4. **Capture your first note:** Click the download icon in the left ribbon, or open the Command Palette (`Cmd/Ctrl + P`) and run **Extract source content** (or **Extract source from clipboard**). You can test offline immediately with the bundled sample file `examples/article.html`.

## Verify & build from source

Run the local smoke test (no network or API keys required):

```bash
python3 tests/smoke.py
```

The smoke test verifies schema v3 extraction on `examples/article.html` (preserving bilingual text, headings, and lists while removing navigation and footer), verifies short-page rejection, and verifies that provider fallback refuses to send requests when unconfigured.

To rebuild `obsidian-plugin/main.js` from TypeScript (`main.ts`):

```bash
cd obsidian-plugin && npm ci && npm run build
```

*Verification boundary:* Automated tests cover the bundled Python runtime (`tests/smoke.py`) and syntax checks; interactive first-run verification on a fresh Obsidian desktop Vault and optional third-party providers should be tested in your own environment.

## Data handling, optional fallbacks & limits

- **Local-first by default:** A public URL is fetched directly from the source site; a local HTML file runs fully offline. Optional third-party fallback providers (**AnySearch** / **Tavily**) are **Disabled** by default and refuse to send requests unless explicitly enabled and configured with credentials stored outside your Vault.
- **No AI summary on save:** Saving a note never calls an LLM to rewrite or summarize the article.
- **Limits:** Sign-in walls, paywalls, regional blocks, dynamic rendering, and unavailable media can limit capture. Do not bypass access controls. Only archive material you have permission to store, and treat captured webpage text as untrusted input if you later pass it to an AI.

## License & notices

All first-party plugin TypeScript code, bundled Python runtime scripts, and documentation in this repository are released under the [MIT License](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for optional third-party tools installed separately under their own licenses.

*Maintenance note: Shared from my personal workflow as-is. Bug reports and small PRs are welcome; feature requests outside the core source-capture scope may not be prioritized.*

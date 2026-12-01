# Third-Party Notices

## Built-in Python Runtime

The bundled article extractor under `obsidian-plugin/runtime/` uses only the Python standard library for core HTML extraction and requires no bundled third-party Python packages.

## Optional External Tools (Not Bundled)

### XHS-Downloader
- Project: https://github.com/JoeanAmier/XHS-Downloader
- License: GPL-3.0

XHS-Downloader is **not** bundled in this repository. If a user separately installs optional media adapters in their own environment, those tools remain governed by their respective upstream licenses.

## Obsidian Plugin Build DevDependencies

Development and bundling dependencies for compiling `obsidian-plugin/main.ts` into `main.js` are listed in `obsidian-plugin/package.json` and `obsidian-plugin/package-lock.json`; their respective upstream licenses apply.

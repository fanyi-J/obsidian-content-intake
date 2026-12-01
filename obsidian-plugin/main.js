var __create = Object.create;
var __defProp = Object.defineProperty;
var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
var __getOwnPropNames = Object.getOwnPropertyNames;
var __getProtoOf = Object.getPrototypeOf;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __export = (target, all) => {
  for (var name in all)
    __defProp(target, name, { get: all[name], enumerable: true });
};
var __copyProps = (to, from, except, desc) => {
  if (from && typeof from === "object" || typeof from === "function") {
    for (let key of __getOwnPropNames(from))
      if (!__hasOwnProp.call(to, key) && key !== except)
        __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
  }
  return to;
};
var __toESM = (mod, isNodeMode, target) => (target = mod != null ? __create(__getProtoOf(mod)) : {}, __copyProps(
  // If the importer is in node compatibility mode or this is not an ESM
  // file that has been converted to a CommonJS file using a Babel-
  // compatible transform (i.e. "__esModule" has not been set), then set
  // "default" to the CommonJS "module.exports" for node compatibility.
  isNodeMode || !mod || !mod.__esModule ? __defProp(target, "default", { value: mod, enumerable: true }) : target,
  mod
));
var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

// main.ts
var main_exports = {};
__export(main_exports, {
  default: () => ContentIntakePlugin
});
module.exports = __toCommonJS(main_exports);
var import_obsidian2 = require("obsidian");

// xhs-browser.ts
var import_obsidian = require("obsidian");
function normalizeXhsSource(source) {
  for (let i = 0; i < 4; i++) {
    try {
      const url = new URL(source);
      if (!/^https?:$/.test(url.protocol) || !/(^|\.)(xiaohongshu|rednote)\.com$/.test(url.hostname) || url.pathname.replace(/\/$/, "") !== "/login") break;
      const target = url.searchParams.get("redirectPath");
      if (!target) break;
      const dest = new URL(target, url);
      if (!/^https?:$/.test(dest.protocol) || !/(^|\.)(xiaohongshu|rednote)\.com$/.test(dest.hostname) || dest.username || dest.password) break;
      dest.protocol = "https:";
      if (dest.href === source) break;
      source = dest.href;
    } catch {
      break;
    }
  }
  return source;
}
function xhsNoteId(source) {
  try {
    const url = new URL(normalizeXhsSource(source));
    if (url.username || url.password) return "";
    if (url.protocol !== "https:" || !/(^|\.)(xiaohongshu|rednote)\.com$/.test(url.hostname)) return "";
    return url.pathname.match(/^\/(?:explore|discovery\/item)\/([a-zA-Z0-9_-]+)\/?$/)?.[1] || "";
  } catch {
    return "";
  }
}
function isXhsSource(source) {
  if (xhsNoteId(source)) return true;
  try {
    const url = new URL(source);
    return /^https?:$/.test(url.protocol) && /(^|\.)xhslink\.(com|cn)$/.test(url.hostname) && !url.username && !url.password;
  } catch {
    return false;
  }
}
function readXhsNote() {
  if (!/(^|\.)(xiaohongshu|rednote)\.com$/.test(location.hostname)) return null;
  const container = document.getElementById("noteContainer");
  const title = document.getElementById("detail-title");
  const description = document.getElementById("detail-desc");
  if (!container || !title || !description || !container.contains(title) || !container.contains(description)) return null;
  const mediaUrl = (value) => {
    try {
      const url = new URL(value, location.href);
      if (!value || !/^https?:$/.test(url.protocol) || !/(^|\.)(xhscdn|rednotecdn)\.com$/.test(url.hostname) || url.username || url.password || url.port && url.port !== "443") return "";
      url.protocol = "https:";
      return url.href;
    } catch {
      return "";
    }
  };
  const meta = (name) => Array.from(document.querySelectorAll(`meta[property="${name}"]`)).map((el) => mediaUrl(el.content)).filter(Boolean);
  const candidates = [];
  const addImage = (value, el) => {
    const url = mediaUrl(value);
    if (!url) return;
    const slide = el.closest("[data-swiper-slide-index], [data-index]");
    const rawIndex = slide?.getAttribute("data-swiper-slide-index") ?? slide?.getAttribute("data-index");
    const index = rawIndex != null && /^\d+$/.test(rawIndex) ? Number(rawIndex) : Number.MAX_SAFE_INTEGER;
    candidates.push({ url, index, order: candidates.length });
  };
  container.querySelectorAll(".media-container img:not(.avatar-item), .note-slider img:not(.avatar-item)").forEach((img) => addImage(img.currentSrc || img.getAttribute("src") || img.getAttribute("data-src") || "", img));
  container.querySelectorAll(".media-container [style], .note-slider [style]").forEach((el) => {
    const match = el.style.backgroundImage.match(/^url\(["']?(.*?)["']?\)$/);
    if (match) addImage(match[1], el);
  });
  candidates.sort((a, b) => a.index - b.index || a.order - b.order);
  const images = [];
  const keys = /* @__PURE__ */ new Set();
  for (const item of candidates) {
    const parsed = new URL(item.url);
    const key = parsed.pathname.split("/").pop()?.split("!")[0] || item.url;
    if (!keys.has(key)) {
      keys.add(key);
      images.push(item.url);
    }
  }
  const video = container.querySelector("video");
  const hasVideo = !!video || container.getAttribute("data-type") === "video";
  const fraction = container.querySelector(".media-container .fraction, .note-slider .fraction")?.textContent || "";
  const declaredCount = Number(fraction.match(/\d+\s*\/\s*(\d+)/)?.[1] || 0);
  if (hasVideo && !images.length) {
    const cover = meta("og:image").filter((url) => !/avatar|logo|static/i.test(new URL(url).hostname + new URL(url).pathname)).pop();
    if (cover) images.push(cover);
  }
  const expectedImageCount = hasVideo ? images.length : Math.max(declaredCount, images.length);
  return {
    url: location.href,
    title: title.textContent?.trim() || "",
    description: (description.textContent || "").replace(/^[ \t]+$/gm, "").replace(/\n{3,}/g, "\n\n").trim(),
    author: container.querySelector(".author-wrapper .username, .author-wrapper .name")?.textContent?.trim() || "",
    dateText: container.querySelector(".bottom-container .date, .note-content .date")?.textContent?.trim() || "",
    images,
    video: meta("og:video").pop() || mediaUrl(video?.currentSrc || ""),
    hasVideo,
    expectedImageCount,
    mediaComplete: hasVideo || images.length > 0 && images.length >= expectedImageCount
  };
}
var XhsBrowserModal = class extends import_obsidian.Modal {
  constructor(app, source, finish) {
    super(app);
    this.source = source;
    this.finish = finish;
  }
  guest;
  timer;
  done = false;
  reading = false;
  started = 0;
  previous = "";
  statusEl;
  onOpen() {
    this.modalEl.addClass("content-intake-browser-modal");
    this.modalEl.style.width = "min(1100px, 94vw)";
    this.contentEl.createEl("h2", { text: "\u52A0\u8F7D\u5C0F\u7EA2\u4E66\u7B14\u8BB0" });
    this.statusEl = this.contentEl.createEl("p", { text: "\u6B63\u6587\u663E\u793A\u540E\u81EA\u52A8\u7EE7\u7EED\u4FDD\u5B58\u3002\u82E5\u7F51\u9875\u8981\u6C42\u767B\u5F55\u6216\u9A8C\u8BC1\uFF0C\u8BF7\u5728\u8FD9\u91CC\u81EA\u884C\u5B8C\u6210\u3002" });
    const guest = document.createElement("webview");
    guest.setAttribute("partition", "content-intake-xhs");
    guest.setAttribute("webpreferences", "contextIsolation=yes,sandbox=yes,nodeIntegration=no");
    guest.style.cssText = "display:flex;width:100%;height:65vh;border:1px solid var(--background-modifier-border);";
    this.guest = guest;
    this.started = Date.now();
    guest.addEventListener("dom-ready", () => {
      void this.inspect();
    });
    guest.addEventListener("did-fail-load", (event) => {
      const failure = event;
      if (failure.isMainFrame && failure.errorCode !== -3 && this.statusEl) this.statusEl.setText("\u7F51\u9875\u52A0\u8F7D\u5931\u8D25\uFF0C\u53EF\u5173\u95ED\u540E\u91CD\u8BD5\uFF1B\u672A\u4FDD\u5B58\u7A7A\u767D\u7B14\u8BB0\u3002");
    });
    this.contentEl.appendChild(guest);
    guest.setAttribute("src", normalizeXhsSource(this.source));
    const cancel = this.contentEl.createEl("button", { text: "\u53D6\u6D88" });
    cancel.style.marginTop = "12px";
    cancel.addEventListener("click", () => this.close());
    this.timer = window.setInterval(() => {
      void this.inspect();
    }, 1e3);
  }
  async inspect() {
    if (this.done || this.reading || !this.guest) return;
    if (Date.now() - this.started > 18e4) {
      if (this.statusEl) this.statusEl.setText("\u4ECD\u672A\u8BFB\u5230\u7B14\u8BB0\u6B63\u6587\u3002\u8BF7\u5173\u95ED\u7A97\u53E3\uFF0C\u786E\u8BA4\u539F\u94FE\u63A5\u53EF\u8BBF\u95EE\u540E\u91CD\u8BD5\u3002");
      if (this.timer) window.clearInterval(this.timer);
      return;
    }
    this.reading = true;
    try {
      const note = await this.guest.executeJavaScript(`(${readXhsNote.toString()})()`);
      const expected = xhsNoteId(this.source);
      if (!note || !xhsNoteId(note.url) || expected && xhsNoteId(note.url) !== expected || !note.title || !note.description && !note.images.length && !note.video) return;
      if (note.mediaComplete === false) {
        this.previous = "";
        this.statusEl?.setText(`\u6B63\u5728\u8BFB\u53D6\u7B14\u8BB0\u56FE\u7247\uFF08${note.images.length}/${note.expectedImageCount || "\u5F85\u786E\u8BA4"}\uFF09\uFF0C\u56FE\u7247\u9F50\u5168\u540E\u624D\u4F1A\u4FDD\u5B58\u3002`);
        return;
      }
      const signature = JSON.stringify(note);
      if (signature !== this.previous) {
        this.previous = signature;
        return;
      }
      this.done = true;
      this.finish(note);
      this.close();
    } catch {
    } finally {
      this.reading = false;
    }
  }
  onClose() {
    if (this.timer) window.clearInterval(this.timer);
    this.guest?.remove();
    this.contentEl.empty();
    if (!this.done) {
      this.done = true;
      this.finish(null);
    }
  }
};

// xhs-media.ts
var import_node_https = require("node:https");
var MAX_MEDIA_BYTES = 256 * 1024 * 1024;
var DOWNLOAD_TIMEOUT_MS = 9e4;
function downloadXhsMedia(sourceUrl, referer, redirects = 0) {
  return new Promise((resolve, reject) => {
    let url;
    try {
      url = new URL(sourceUrl);
      if (!/^https?:$/.test(url.protocol) || !/(^|\.)(xhscdn|rednotecdn)\.com$/.test(url.hostname) || url.username || url.password || url.port && url.port !== "443") {
        throw new Error("unsupported media host");
      }
      url.protocol = "https:";
    } catch (error) {
      reject(error);
      return;
    }
    let settled = false;
    let timer;
    const finish = (error, bytes) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      if (error) reject(error);
      else resolve(bytes);
    };
    const request = (0, import_node_https.get)(url, { headers: { Referer: referer } }, (response) => {
      const status = response.statusCode || 0;
      if ([301, 302, 303, 307, 308].includes(status) && response.headers.location) {
        response.resume();
        if (redirects >= 3) {
          finish(new Error("too many media redirects"));
          return;
        }
        if (timer) clearTimeout(timer);
        downloadXhsMedia(new URL(response.headers.location, url).href, referer, redirects + 1).then((bytes) => finish(void 0, bytes), (error) => finish(error));
        return;
      }
      if (status !== 200) {
        response.resume();
        finish(new Error(`HTTP ${status}`));
        return;
      }
      const expected = Number(response.headers["content-length"] || 0);
      if (expected > MAX_MEDIA_BYTES) {
        response.destroy();
        finish(new Error("media exceeds 256 MB"));
        return;
      }
      let size = 0;
      const chunks = [];
      response.on("data", (chunk) => {
        size += chunk.length;
        if (size > MAX_MEDIA_BYTES) {
          response.destroy();
          finish(new Error("media exceeds 256 MB"));
          return;
        }
        chunks.push(chunk);
      });
      response.on("end", () => {
        if (!size || expected > 0 && expected !== size) {
          finish(new Error("incomplete media download"));
          return;
        }
        finish(void 0, Buffer.concat(chunks, size));
      });
      response.on("aborted", () => finish(new Error("media download aborted")));
      response.on("error", (error) => finish(error));
    });
    request.on("error", (error) => finish(error));
    timer = setTimeout(() => {
      request.destroy();
      finish(new Error("media download timed out"));
    }, DOWNLOAD_TIMEOUT_MS);
  });
}

// main.ts
var import_node_child_process = require("node:child_process");
var import_node_fs = require("node:fs");
var import_node_os = require("node:os");
var import_node_path = __toESM(require("node:path"));
var import_node_util = require("node:util");
var execFileAsync = (0, import_node_util.promisify)(import_node_child_process.execFile);
var DEFAULT_SETTINGS = {
  pythonPath: "python3",
  extractorPath: "",
  providerEnvFile: "",
  providerMode: "off",
  destinationFolder: "Inbox/Extracted",
  attachmentFolder: "Attachments/Content Intake",
  copyImages: true,
  openAfterExtract: true
};
function expandHome(value) {
  if (value === "~") return (0, import_node_os.homedir)();
  if (value.startsWith("~/")) return import_node_path.default.join((0, import_node_os.homedir)(), value.slice(2));
  return value;
}
function normalizeSourceInput(value) {
  const source = value.trim();
  if (/^(?:\/|~\/|file:\/\/|[A-Za-z]:[\\/])/.test(source)) return source;
  const match = source.match(/https?:\/\/[^\s<>"“”]+/i);
  return match ? match[0].replace(/[，。；！、）】》]+$/g, "") : source;
}
function yamlString(value) {
  return JSON.stringify(value ?? "");
}
function sourceDescriptionExcerpt(value, maxLength = 360) {
  const normalized = value.replace(/\s+/g, " ").trim();
  return normalized.length > maxLength ? `${normalized.slice(0, maxLength).trimEnd()}\u2026` : normalized;
}
function localDateFromIso(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value.slice(0, 10);
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}
function sanitizeSegment(value, fallback = "Untitled") {
  const cleaned = value.replace(/[\\/:*?"<>|#^[\]]/g, "-").replace(/\s+/g, " ").replace(/[. ]+$/g, "").trim();
  return cleaned.slice(0, 120) || fallback;
}
function parseExtractorOutput(stdout) {
  const trimmed = stdout.trim();
  if (!trimmed) throw new Error("Extractor returned no JSON output.");
  const payload = JSON.parse(trimmed);
  if (![1, 2, 3].includes(payload.schema_version) || !payload.source || !Array.isArray(payload.attachments)) {
    throw new Error("Extractor returned an unsupported result contract.");
  }
  payload.description = payload.description || "";
  return payload;
}
function stripOcrDocumentHeading(value) {
  return value.replace(/^# (?:Image|Frame) OCR\s*\n+/i, "").trim();
}
var SourceModal = class extends import_obsidian2.Modal {
  constructor(app, submit) {
    super(app);
    this.submit = submit;
  }
  source = "";
  onOpen() {
    this.modalEl.addClass("content-intake-modal");
    this.contentEl.createEl("h2", { text: "Extract source content" });
    this.contentEl.createEl("p", {
      text: "Paste a public URL or local file path. The plugin saves extracted source content only\u2014no summary, tags, or recommendations.",
      cls: "content-intake-modal__hint"
    });
    new import_obsidian2.Setting(this.contentEl).setName("Source").addText((text) => {
      text.setPlaceholder("https://example.com/article").onChange((value) => this.source = value.trim());
      text.inputEl.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && this.source) void this.finish();
      });
      window.setTimeout(() => text.inputEl.focus(), 0);
    });
    const actions = this.contentEl.createDiv({ cls: "content-intake-modal__actions" });
    const cancel = actions.createEl("button", { text: "Cancel" });
    cancel.addEventListener("click", () => this.close());
    const extract = actions.createEl("button", { text: "Extract", cls: "mod-cta" });
    extract.addEventListener("click", () => void this.finish());
  }
  async finish() {
    if (!this.source) {
      new import_obsidian2.Notice("Enter a URL or local file path.");
      return;
    }
    const source = this.source;
    this.close();
    await this.submit(source);
  }
  onClose() {
    this.contentEl.empty();
  }
};
var ContentIntakePlugin = class extends import_obsidian2.Plugin {
  settings = DEFAULT_SETTINGS;
  async onload() {
    await this.loadSettings();
    this.addRibbonIcon("download", "Extract source content", () => this.openSourceModal());
    this.addCommand({
      id: "extract-source",
      name: "Extract source content",
      callback: () => this.openSourceModal()
    });
    this.addCommand({
      id: "extract-clipboard-source",
      name: "Extract source from clipboard",
      callback: async () => {
        const source = (await navigator.clipboard.readText()).trim();
        if (!source) {
          new import_obsidian2.Notice("The clipboard is empty.");
          return;
        }
        await this.extractToVault(source);
      }
    });
    this.addSettingTab(new ContentIntakeSettingTab(this.app, this));
  }
  openSourceModal() {
    new SourceModal(this.app, (source) => this.extractToVault(source)).open();
  }
  async extractorPath() {
    if (this.settings.extractorPath.trim()) return expandHome(this.settings.extractorPath.trim());
    const adapter = this.app.vault.adapter;
    if (adapter instanceof import_obsidian2.FileSystemAdapter) {
      const bundled = import_node_path.default.join(
        adapter.getBasePath(),
        ".obsidian",
        "plugins",
        this.manifest.id,
        "runtime",
        "extract_content.py"
      );
      try {
        await import_node_fs.promises.access(bundled);
        return bundled;
      } catch {
        throw new Error(`Bundled extractor not found at ${bundled}. Keep runtime/ inside the plugin folder or set Extractor path in settings.`);
      }
    }
    throw new Error("Bundled extractor requires Obsidian Desktop with a local filesystem Vault.");
  }
  async runExtractor(source, outputDir) {
    const extractor = await this.extractorPath();
    const args = [
      extractor,
      source,
      "--output-dir",
      outputDir,
      "--provider",
      isXhsSource(source) ? "off" : this.settings.providerMode,
      "--schema-version",
      "3",
      "--json"
    ];
    const providerEnv = expandHome(this.settings.providerEnvFile.trim());
    if (providerEnv) args.push("--provider-env-file", providerEnv);
    const python = expandHome(this.settings.pythonPath.trim() || "python3");
    const toolPath = [...new Set([
      ...import_node_path.default.isAbsolute(python) ? [import_node_path.default.dirname(python)] : [],
      ...process.platform === "darwin" ? ["/opt/homebrew/bin", "/usr/local/bin"] : [],
      ...(process.env.PATH || "").split(import_node_path.default.delimiter)
    ].filter(Boolean))].join(import_node_path.default.delimiter);
    try {
      const { stdout } = await execFileAsync(python, args, {
        timeout: 15 * 60 * 1e3,
        maxBuffer: 24 * 1024 * 1024,
        env: {
          ...process.env,
          PATH: toolPath,
          CONTENT_INTAKE_LINK_CAPTURE: "1",
          ...providerEnv ? { CONTENT_INTAKE_PROVIDER_ENV: providerEnv } : {}
        }
      });
      return parseExtractorOutput(stdout);
    } catch (error) {
      const errorStdout = typeof error === "object" && error !== null && "stdout" in error ? error.stdout : "";
      const stdout = typeof errorStdout === "string" ? errorStdout : Buffer.isBuffer(errorStdout) ? errorStdout.toString("utf8") : "";
      if (stdout.trim()) {
        try {
          return parseExtractorOutput(stdout);
        } catch {
        }
      }
      throw error;
    }
  }
  async extractToVault(source) {
    source = normalizeSourceInput(source);
    const notice = new import_obsidian2.Notice("Extracting source content\u2026", 0);
    const temporaryDir = await import_node_fs.promises.mkdtemp(import_node_path.default.join((0, import_node_os.tmpdir)(), "content-intake-obsidian-"));
    try {
      let result = await this.runExtractor(source, temporaryDir);
      if (result.status !== "completed" && isXhsSource(source)) {
        notice.setMessage("\u6B63\u5728\u7528\u7F51\u9875\u9884\u89C8\u52A0\u8F7D\u5C0F\u7EA2\u4E66\u6B63\u6587\u2026");
        const browserNote = await new Promise((resolve) => {
          new XhsBrowserModal(this.app, source, resolve).open();
        });
        if (!browserNote) {
          notice.hide();
          return;
        }
        notice.setMessage("\u6B63\u6587\u5DF2\u8BFB\u53D6\uFF0C\u6B63\u5728\u4FDD\u5B58\u539F\u56FE\u548C\u5A92\u4F53\u2026");
        result = await this.browserNoteResult(source, browserNote, temporaryDir);
      }
      if (result.status !== "completed") {
        throw new Error(result.limitations.join("; ") || "No usable source content was extracted.");
      }
      const note = await this.writeResult(result);
      notice.hide();
      const limitHint = result.limitations.length ? ` (with ${result.limitations.length} limitation note${result.limitations.length > 1 ? "s" : ""} at the bottom)` : "";
      new import_obsidian2.Notice(`Extracted to ${note.path}${limitHint}`);
      if (this.settings.openAfterExtract) await this.app.workspace.getLeaf(false).openFile(note);
    } catch (error) {
      notice.hide();
      const message = error instanceof Error ? error.message : String(error);
      new import_obsidian2.Notice(`Content extraction failed: ${message}`, 1e4);
    } finally {
      await import_node_fs.promises.rm(temporaryDir, { recursive: true, force: true });
    }
  }
  async browserNoteResult(source, note, outputDir) {
    if (!isXhsSource(source) || !xhsNoteId(note.url) || xhsNoteId(source) && xhsNoteId(source) !== xhsNoteId(note.url)) throw new Error("\u7F51\u9875\u4E0E\u5F85\u4FDD\u5B58\u7684\u5C0F\u7EA2\u4E66\u7B14\u8BB0\u4E0D\u4E00\u81F4\uFF0C\u672A\u5199\u5165\u3002 ");
    if (note.mediaComplete === false || note.expectedImageCount && note.images.length < note.expectedImageCount) throw new Error("\u7B14\u8BB0\u56FE\u7247\u5C1A\u672A\u8BFB\u53D6\u5B8C\u6574\uFF0C\u672A\u5199\u5165\u6B8B\u7F3A\u7B14\u8BB0\u3002 ");
    const attachments = [];
    const limitations = [];
    let body = note.description;
    const media = this.settings.copyImages ? [...note.images.map((url) => ({ url, role: "image" })), ...note.video ? [{ url: note.video, role: "video" }] : []] : [];
    for (const [index, asset] of media.entries()) {
      try {
        const url = new URL(asset.url);
        if (!/^https?:$/.test(url.protocol) || !/(^|\.)(xhscdn|rednotecdn)\.com$/.test(url.hostname) || url.username || url.password) throw new Error("unsupported media host");
        url.protocol = "https:";
        const bytes = await downloadXhsMedia(url.href, source);
        if (!bytes.length || bytes.length > 256 * 1024 * 1024) throw new Error("media size out of bounds");
        let extension = "";
        let mime = "";
        if (asset.role === "video" && bytes.subarray(4, 8).toString() === "ftyp") {
          extension = "mp4";
          mime = "video/mp4";
        }
        if (asset.role === "image") {
          if (bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255) {
            extension = "jpg";
            mime = "image/jpeg";
          } else if (bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) {
            extension = "png";
            mime = "image/png";
          } else if (bytes.subarray(0, 4).toString() === "RIFF" && bytes.subarray(8, 12).toString() === "WEBP") {
            extension = "webp";
            mime = "image/webp";
          } else if (bytes.subarray(0, 6).toString().match(/^GIF8[79]a$/)) {
            extension = "gif";
            mime = "image/gif";
          }
        }
        if (!extension) throw new Error("response was not a supported media file");
        const filename = `${asset.role}-${String(index + 1).padStart(3, "0")}.${extension}`;
        const file = import_node_path.default.join(outputDir, filename);
        await import_node_fs.promises.writeFile(file, bytes);
        attachments.push({ role: asset.role, path: file, filename, mime_type: mime, bytes: bytes.length });
        if (asset.role === "image") body += `

![\u7B14\u8BB0\u56FE\u7247 ${index + 1}](<attachments/${filename}>)`;
      } catch {
        limitations.push(asset.role === "video" ? "\u539F\u89C6\u9891\u672A\u80FD\u4E0B\u8F7D\uFF1B\u8BF7\u901A\u8FC7\u539F\u6587\u94FE\u63A5\u89C2\u770B\u3002" : `\u7B2C ${index + 1} \u5F20\u539F\u56FE\u672A\u80FD\u4E0B\u8F7D\u3002`);
        if (asset.role === "image") body += `

![\u539F\u56FE\uFF08\u8FDC\u7A0B\u94FE\u63A5\uFF09](<${asset.url}>)`;
      }
    }
    if (this.settings.copyImages && !note.hasVideo && note.expectedImageCount && attachments.filter((a) => a.role === "image").length < note.expectedImageCount) {
      throw new Error(`\u56FE\u7247\u672A\u5168\u90E8\u4E0B\u8F7D\uFF08${attachments.filter((a) => a.role === "image").length}/${note.expectedImageCount}\uFF09\uFF0C\u672A\u5199\u5165\u6B8B\u7F3A\u7B14\u8BB0\uFF0C\u8BF7\u91CD\u8BD5\u3002`);
    }
    if (note.hasVideo) {
      body += `

[\u5728\u5C0F\u7EA2\u4E66\u67E5\u770B\u539F\u89C6\u9891](<${source}>)`;
      limitations.push(attachments.some((a) => a.role === "video") ? "\u539F\u89C6\u9891\u5DF2\u4FDD\u5B58\uFF1B\u672A\u751F\u6210\u8BED\u97F3\u8F6C\u5199\u6216\u753B\u9762\u89E3\u6790\u3002" : "\u8FD9\u662F\u89C6\u9891\u7B14\u8BB0\uFF1B\u6B63\u6587\u4E3A\u4F5C\u8005\u914D\u6587\uFF0C\u672A\u5305\u542B\u89C6\u9891\u8BED\u97F3\u8F6C\u5199\u6216\u753B\u9762\u89E3\u6790\u3002");
    }
    if (!this.settings.copyImages && (note.images.length || note.hasVideo)) limitations.push("\u5DF2\u6309\u8BBE\u7F6E\u8DF3\u8FC7\u56FE\u7247\u548C\u5A92\u4F53\u9644\u4EF6\u590D\u5236\u3002 ");
    if (!note.description && !attachments.length) throw new Error("\u672A\u53D6\u5F97\u53EF\u7528\u6B63\u6587\u6216\u5A92\u4F53\uFF0C\u672A\u5199\u5165\u7A7A\u767D\u7B14\u8BB0\u3002 ");
    return {
      schema_version: 3,
      status: "completed",
      source,
      canonical_url: note.url,
      title: note.title,
      author: note.author,
      description: note.description,
      published_at: "",
      extracted_at: (/* @__PURE__ */ new Date()).toISOString(),
      platform: "xiaohongshu",
      content_type: note.hasVideo ? "video" : "article",
      body_markdown: body,
      transcript_markdown: "",
      attachments,
      capture: {
        method: "xiaohongshu_browser_dom",
        core_status: "captured",
        provider_status: "not_needed",
        evidence_quality: "visible_note_dom",
        completeness: note.hasVideo ? "description_and_available_video" : "description_and_all_note_images"
      },
      limitations
    };
  }
  async ensureFolder(folder) {
    const normalized = (0, import_obsidian2.normalizePath)(folder).replace(/^\/+|\/+$/g, "");
    if (!normalized) return;
    const parts = normalized.split("/");
    let current = "";
    for (const part of parts) {
      current = current ? `${current}/${part}` : part;
      if (!this.app.vault.getAbstractFileByPath(current)) await this.app.vault.createFolder(current);
    }
  }
  async uniquePath(folder, filename) {
    const base = (0, import_obsidian2.normalizePath)(folder ? `${folder}/${filename}` : filename);
    if (!this.app.vault.getAbstractFileByPath(base)) return base;
    const extension = import_node_path.default.posix.extname(filename);
    const stem = filename.slice(0, filename.length - extension.length);
    for (let index = 2; index < 1e3; index += 1) {
      const candidate = (0, import_obsidian2.normalizePath)(folder ? `${folder}/${stem} ${index}${extension}` : `${stem} ${index}${extension}`);
      if (!this.app.vault.getAbstractFileByPath(candidate)) return candidate;
    }
    throw new Error("Could not choose a unique note filename.");
  }
  async importImages(result, noteStem) {
    if (!this.settings.copyImages) return [];
    const images = result.attachments.filter(
      (attachment) => ["image", "frame", "decoration"].includes(attachment.role) && attachment.mime_type.startsWith("image/")
    );
    if (!images.length) return [];
    const folder = (0, import_obsidian2.normalizePath)(`${this.settings.attachmentFolder}/${sanitizeSegment(noteStem)}`);
    await this.ensureFolder(folder);
    const embeds = [];
    for (const [index, attachment] of images.entries()) {
      const source = await import_node_fs.promises.readFile(attachment.path);
      const filename = sanitizeSegment(attachment.filename, `image-${index + 1}`);
      const target = await this.uniquePath(folder, filename);
      await this.app.vault.createBinary(target, source.buffer.slice(source.byteOffset, source.byteOffset + source.byteLength));
      embeds.push(`![[${target}]]`);
    }
    return embeds;
  }
  async readOcrText(result) {
    const parts = [];
    for (const attachment of result.attachments.filter((value) => value.role === "ocr")) {
      try {
        const value = stripOcrDocumentHeading(await import_node_fs.promises.readFile(attachment.path, "utf8"));
        if (value) parts.push(value);
      } catch {
        result.limitations.push(`Could not import OCR text: ${attachment.filename}.`);
      }
    }
    return parts.join("\n\n");
  }
  buildMarkdown(result, imageEmbeds, ocrText, layoutLink = "", mediaEmbeds = []) {
    let body = result.body_markdown.trim();
    const usedEmbeds = /* @__PURE__ */ new Set();
    const images = result.attachments.filter(
      (attachment) => ["image", "frame", "decoration"].includes(attachment.role) && attachment.mime_type.startsWith("image/")
    );
    images.forEach((attachment, index) => {
      const destination = `(<attachments/${attachment.filename}>)`;
      body = body.replace(/!\[[^\]]*\]\(<[^>]+>\)/g, (match) => {
        if (!match.endsWith(destination)) return match;
        const embed = imageEmbeds[index];
        if (embed) {
          usedEmbeds.add(embed);
          return embed;
        }
        return "[\u539F\u6587\u56FE\u7247\uFF1A\u672A\u590D\u5236\u9644\u4EF6]";
      });
      const htmlSource = `src="attachments/${attachment.filename}"`;
      if (body.includes(htmlSource)) {
        const embed = imageEmbeds[index];
        if (embed) {
          const target = embed.slice(3, -2);
          usedEmbeds.add(embed);
          body = body.split(htmlSource).join(`src="${this.app.vault.adapter.getResourcePath(target)}"`);
        } else {
          body = body.split(htmlSource).join('alt="\u539F\u6587\u56FE\u7247\uFF1A\u672A\u590D\u5236\u9644\u4EF6"');
        }
      }
    });
    const remainingEmbeds = imageEmbeds.filter((embed, index) => images[index]?.role !== "decoration" && !usedEmbeds.has(embed));
    const created = localDateFromIso(result.extracted_at);
    const hasLeadingH1 = /^#\s+/.test(body);
    const lines = [
      "---",
      `title: ${yamlString(result.title || "Untitled")}`,
      `source: ${yamlString(result.canonical_url || result.source)}`,
      `author: ${yamlString(result.author)}`,
      ...result.published_at ? [`published: ${yamlString(result.published_at)}`] : [],
      `created: ${yamlString(created)}`,
      ...result.platform === "xiaohongshu" ? [] : [
        `description: ${yamlString(sourceDescriptionExcerpt(result.description))}`,
        `extracted: ${yamlString(result.extracted_at)}`,
        `platform: ${yamlString(result.platform)}`,
        `content_type: ${yamlString(result.content_type)}`,
        `extraction_method: ${yamlString(result.capture.method)}`
      ],
      "---",
      "",
      ...hasLeadingH1 ? [] : [`# ${result.title || "Untitled"}`, ""],
      ...layoutLink ? [layoutLink, ""] : [],
      body
    ];
    if (result.transcript_markdown.trim()) {
      lines.push("", "## Transcript", "", result.transcript_markdown.trim());
    }
    if (ocrText) {
      lines.push(
        "",
        "> [!info]- \u56FE\u7247 OCR\uFF08\u673A\u5668\u8BC6\u522B\uFF0C\u53EF\u80FD\u8BEF\u8BFB\uFF1B\u4EE5\u539F\u56FE\u4E3A\u51C6\uFF09",
        ...ocrText.split("\n").map((line) => `> ${line}`)
      );
    }
    if (remainingEmbeds.length) {
      lines.push("", ...result.platform === "xiaohongshu" ? [] : ["## Source images", ""], remainingEmbeds.join("\n\n"));
    }
    if (mediaEmbeds.length) lines.push("", "## \u539F\u59CB\u5A92\u4F53", "", mediaEmbeds.join("\n\n"));
    if (result.limitations.length) {
      lines.push("", "## Extraction limitations", "", ...result.limitations.map((value) => `- ${value}`));
    }
    return `${lines.join("\n").trim()}
`;
  }
  async importMedia(result, noteStem) {
    if (!this.settings.copyImages) return [];
    const media = result.attachments.filter((a) => (a.role === "video" || a.role === "audio") && /^(video|audio)\//.test(a.mime_type));
    if (!media.length) return [];
    const folder = (0, import_obsidian2.normalizePath)(`${this.settings.attachmentFolder}/${sanitizeSegment(noteStem)}`);
    await this.ensureFolder(folder);
    const embeds = [];
    for (const attachment of media) {
      const bytes = await import_node_fs.promises.readFile(attachment.path);
      const target = await this.uniquePath(folder, sanitizeSegment(attachment.filename));
      await this.app.vault.createBinary(target, bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength));
      embeds.push(`![[${target}]]`);
    }
    return embeds;
  }
  async importOriginalLayout(result, noteStem, imageEmbeds) {
    const source = result.attachments.find((attachment) => attachment.role === "original_html");
    if (!source) return "";
    if (!this.settings.copyImages) return "";
    const folder = (0, import_obsidian2.normalizePath)(`${this.settings.attachmentFolder}/${sanitizeSegment(noteStem)}`);
    await this.ensureFolder(folder);
    let html = await import_node_fs.promises.readFile(source.path, "utf8");
    const images = result.attachments.filter(
      (attachment) => ["image", "frame", "decoration"].includes(attachment.role) && attachment.mime_type.startsWith("image/")
    );
    images.forEach((attachment, index) => {
      const embed = imageEmbeds[index];
      if (!embed) return;
      const savedName = import_node_path.default.posix.basename(embed.slice(3, -2));
      html = html.split(`src="${attachment.filename}"`).join(`src="${encodeURIComponent(savedName)}"`);
    });
    const target = await this.uniquePath(folder, "\u539F\u6587\u6392\u7248.html");
    await this.app.vault.create(target, html);
    return `[[${target}|\u67E5\u770B\u539F\u6587\u6392\u7248]]`;
  }
  async writeResult(result) {
    const folder = (0, import_obsidian2.normalizePath)(this.settings.destinationFolder).replace(/^\/+|\/+$/g, "");
    await this.ensureFolder(folder);
    const stem = sanitizeSegment(result.title);
    const imageEmbeds = await this.importImages(result, stem);
    const mediaEmbeds = await this.importMedia(result, stem);
    const ocrText = await this.readOcrText(result);
    const layoutLink = await this.importOriginalLayout(result, stem, imageEmbeds);
    const target = await this.uniquePath(folder, `${stem}.md`);
    return this.app.vault.create(target, this.buildMarkdown(result, imageEmbeds, ocrText, layoutLink, mediaEmbeds));
  }
  async loadSettings() {
    this.settings = Object.assign({}, DEFAULT_SETTINGS, await this.loadData());
  }
  async saveSettings() {
    await this.saveData(this.settings);
  }
};
var ContentIntakeSettingTab = class extends import_obsidian2.PluginSettingTab {
  constructor(app, plugin) {
    super(app, plugin);
    this.plugin = plugin;
  }
  display() {
    const { containerEl } = this;
    containerEl.empty();
    containerEl.createEl("h2", { text: "Content Intake" });
    containerEl.createEl("p", {
      text: "The extractor preserves source content. It does not generate summaries, tags, recommendations, or archive records."
    });
    new import_obsidian2.Setting(containerEl).setName("Python executable").setDesc("Use python3 unless your extraction environment has a different executable.").addText((text) => text.setValue(this.plugin.settings.pythonPath).onChange(async (value) => {
      this.plugin.settings.pythonPath = value.trim() || "python3";
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Extractor path").setDesc("Leave empty to use the bundled runtime/extract_content.py inside this plugin folder.").addText((text) => text.setPlaceholder("Automatic").setValue(this.plugin.settings.extractorPath).onChange(async (value) => {
      this.plugin.settings.extractorPath = value.trim();
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Provider credential file").setDesc("Optional env file for AnySearch/Tavily fallback. The plugin never copies keys into notes.").addText((text) => text.setValue(this.plugin.settings.providerEnvFile).onChange(async (value) => {
      this.plugin.settings.providerEnvFile = value.trim();
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Fallback provider").setDesc("Providers run only when normal extraction returns too little source text.").addDropdown((dropdown) => dropdown.addOptions({ auto: "Automatic", anysearch: "AnySearch", tavily: "Tavily", off: "Disabled" }).setValue(this.plugin.settings.providerMode).onChange(async (value) => {
      this.plugin.settings.providerMode = value;
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Destination folder").addText((text) => text.setValue(this.plugin.settings.destinationFolder).onChange(async (value) => {
      this.plugin.settings.destinationFolder = value.trim();
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Attachment folder").addText((text) => text.setValue(this.plugin.settings.attachmentFolder).onChange(async (value) => {
      this.plugin.settings.attachmentFolder = value.trim();
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Copy extracted images").addToggle((toggle) => toggle.setValue(this.plugin.settings.copyImages).onChange(async (value) => {
      this.plugin.settings.copyImages = value;
      await this.plugin.saveSettings();
    }));
    new import_obsidian2.Setting(containerEl).setName("Open note after extraction").addToggle((toggle) => toggle.setValue(this.plugin.settings.openAfterExtract).onChange(async (value) => {
      this.plugin.settings.openAfterExtract = value;
      await this.plugin.saveSettings();
    }));
  }
};

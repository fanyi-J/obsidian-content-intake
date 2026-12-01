import {
  App,
  FileSystemAdapter,
  Modal,
  Notice,
  Plugin,
  PluginSettingTab,
  Setting,
  TFile,
  normalizePath
} from "obsidian";
import { BrowserNote, XhsBrowserModal, xhsNoteId, isXhsSource } from "./xhs-browser";
import { downloadXhsMedia } from "./xhs-media";
import { execFile } from "node:child_process";
import { promises as fs } from "node:fs";
import { homedir, tmpdir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

type ProviderMode = "auto" | "anysearch" | "tavily" | "off";

interface ContentIntakeSettings {
  pythonPath: string;
  extractorPath: string;
  providerEnvFile: string;
  providerMode: ProviderMode;
  destinationFolder: string;
  attachmentFolder: string;
  copyImages: boolean;
  openAfterExtract: boolean;
}

type AttachmentRole = "image" | "frame" | "audio" | "video" | "transcript" | "ocr" | "decoration" | "original_html";

interface ExtractedAttachment {
  role: AttachmentRole;
  path: string;
  filename: string;
  mime_type: string;
  bytes: number;
}

interface ExtractResult {
  schema_version: number;
  status: "completed" | "failed";
  source: string;
  canonical_url: string;
  title: string;
  author: string;
  description: string;
  published_at: string;
  extracted_at: string;
  platform: string;
  content_type: string;
  body_markdown: string;
  transcript_markdown: string;
  attachments: ExtractedAttachment[];
  capture: {
    method: string;
    core_status: string;
    provider_status: string;
    evidence_quality: string;
    completeness: string;
  };
  limitations: string[];
}

const DEFAULT_SETTINGS: ContentIntakeSettings = {
  pythonPath: "python3",
  extractorPath: "",
  providerEnvFile: "",
  providerMode: "off",
  destinationFolder: "Inbox/Extracted",
  attachmentFolder: "Attachments/Content Intake",
  copyImages: true,
  openAfterExtract: true
};

function expandHome(value: string): string {
  if (value === "~") return homedir();
  if (value.startsWith("~/")) return path.join(homedir(), value.slice(2));
  return value;
}

function normalizeSourceInput(value: string): string {
  const source = value.trim();
  if (/^(?:\/|~\/|file:\/\/|[A-Za-z]:[\\/])/.test(source)) return source;
  const match = source.match(/https?:\/\/[^\s<>"“”]+/i);
  return match ? match[0].replace(/[，。；！、）】》]+$/g, "") : source;
}

function yamlString(value: string): string {
  return JSON.stringify(value ?? "");
}

function sourceDescriptionExcerpt(value: string, maxLength = 360): string {
  const normalized = value.replace(/\s+/g, " ").trim();
  return normalized.length > maxLength ? `${normalized.slice(0, maxLength).trimEnd()}…` : normalized;
}

function localDateFromIso(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value.slice(0, 10);
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function sanitizeSegment(value: string, fallback = "Untitled"): string {
  const cleaned = value
    .replace(/[\\/:*?"<>|#^[\]]/g, "-")
    .replace(/\s+/g, " ")
    .replace(/[. ]+$/g, "")
    .trim();
  return cleaned.slice(0, 120) || fallback;
}

function parseExtractorOutput(stdout: string): ExtractResult {
  const trimmed = stdout.trim();
  if (!trimmed) throw new Error("Extractor returned no JSON output.");
  const payload = JSON.parse(trimmed) as ExtractResult;
  if (![1, 2, 3].includes(payload.schema_version) || !payload.source || !Array.isArray(payload.attachments)) {
    throw new Error("Extractor returned an unsupported result contract.");
  }
  payload.description = payload.description || "";
  return payload;
}

function stripOcrDocumentHeading(value: string): string {
  return value.replace(/^# (?:Image|Frame) OCR\s*\n+/i, "").trim();
}

class SourceModal extends Modal {
  private source = "";

  constructor(app: App, private readonly submit: (source: string) => Promise<void>) {
    super(app);
  }

  onOpen(): void {
    this.modalEl.addClass("content-intake-modal");
    this.contentEl.createEl("h2", { text: "Extract source content" });
    this.contentEl.createEl("p", {
      text: "Paste a public URL or local file path. The plugin saves extracted source content only—no summary, tags, or recommendations.",
      cls: "content-intake-modal__hint"
    });

    new Setting(this.contentEl).setName("Source").addText((text) => {
      text
        .setPlaceholder("https://example.com/article")
        .onChange((value) => (this.source = value.trim()));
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

  private async finish(): Promise<void> {
    if (!this.source) {
      new Notice("Enter a URL or local file path.");
      return;
    }
    const source = this.source;
    this.close();
    await this.submit(source);
  }

  onClose(): void {
    this.contentEl.empty();
  }
}

export default class ContentIntakePlugin extends Plugin {
  settings: ContentIntakeSettings = DEFAULT_SETTINGS;

  async onload(): Promise<void> {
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
          new Notice("The clipboard is empty.");
          return;
        }
        await this.extractToVault(source);
      }
    });
    this.addSettingTab(new ContentIntakeSettingTab(this.app, this));
  }

  private openSourceModal(): void {
    new SourceModal(this.app, (source) => this.extractToVault(source)).open();
  }

  private async extractorPath(): Promise<string> {
    if (this.settings.extractorPath.trim()) return expandHome(this.settings.extractorPath.trim());
    const adapter = this.app.vault.adapter;
    if (adapter instanceof FileSystemAdapter) {
      const bundled = path.join(
        adapter.getBasePath(),
        ".obsidian",
        "plugins",
        this.manifest.id,
        "runtime",
        "extract_content.py"
      );
      try {
        await fs.access(bundled);
        return bundled;
      } catch {
        throw new Error(`Bundled extractor not found at ${bundled}. Keep runtime/ inside the plugin folder or set Extractor path in settings.`);
      }
    }
    throw new Error("Bundled extractor requires Obsidian Desktop with a local filesystem Vault.");
  }

  private async runExtractor(source: string, outputDir: string): Promise<ExtractResult> {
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
      ...(path.isAbsolute(python) ? [path.dirname(python)] : []),
      ...(process.platform === "darwin" ? ["/opt/homebrew/bin", "/usr/local/bin"] : []),
      ...(process.env.PATH || "").split(path.delimiter)
    ].filter(Boolean))].join(path.delimiter);
    try {
      const { stdout } = await execFileAsync(python, args, {
        timeout: 15 * 60 * 1000,
        maxBuffer: 24 * 1024 * 1024,
        env: { ...process.env, PATH: toolPath, CONTENT_INTAKE_LINK_CAPTURE: "1",
          ...(providerEnv ? { CONTENT_INTAKE_PROVIDER_ENV: providerEnv } : {}) }
      });
      return parseExtractorOutput(stdout);
    } catch (error) {
      const errorStdout = typeof error === "object" && error !== null && "stdout" in error
        ? (error as { stdout?: unknown }).stdout
        : "";
      const stdout = typeof errorStdout === "string"
        ? errorStdout
        : Buffer.isBuffer(errorStdout)
          ? errorStdout.toString("utf8")
          : "";
      if (stdout.trim()) {
        try {
          return parseExtractorOutput(stdout);
        } catch {
          // Preserve the original process error if its stdout was not a result contract.
        }
      }
      throw error;
    }
  }

  private async extractToVault(source: string): Promise<void> {
    source = normalizeSourceInput(source);
    const notice = new Notice("Extracting source content…", 0);
    const temporaryDir = await fs.mkdtemp(path.join(tmpdir(), "content-intake-obsidian-"));
    try {
      let result = await this.runExtractor(source, temporaryDir);
      if (result.status !== "completed" && isXhsSource(source)) {
        notice.setMessage("正在用网页预览加载小红书正文…");
        const browserNote = await new Promise<BrowserNote | null>(resolve => {
          new XhsBrowserModal(this.app, source, resolve).open();
        });
        if (!browserNote) { notice.hide(); return; }
        notice.setMessage("正文已读取，正在保存原图和媒体…");
        result = await this.browserNoteResult(source, browserNote, temporaryDir);
      }
      if (result.status !== "completed") {
        throw new Error(result.limitations.join("; ") || "No usable source content was extracted.");
      }
      const note = await this.writeResult(result);
      notice.hide();
      const limitHint = result.limitations.length
        ? ` (with ${result.limitations.length} limitation note${result.limitations.length > 1 ? "s" : ""} at the bottom)`
        : "";
      new Notice(`Extracted to ${note.path}${limitHint}`);
      if (this.settings.openAfterExtract) await this.app.workspace.getLeaf(false).openFile(note);
    } catch (error) {
      notice.hide();
      const message = error instanceof Error ? error.message : String(error);
      new Notice(`Content extraction failed: ${message}`, 10000);
    } finally {
      await fs.rm(temporaryDir, { recursive: true, force: true });
    }
  }

  private async browserNoteResult(source: string, note: BrowserNote, outputDir: string): Promise<ExtractResult> {
    if (!isXhsSource(source) || !xhsNoteId(note.url) || (xhsNoteId(source) && xhsNoteId(source) !== xhsNoteId(note.url))) throw new Error("网页与待保存的小红书笔记不一致，未写入。 ");
    if (note.mediaComplete === false || (note.expectedImageCount && note.images.length < note.expectedImageCount)) throw new Error("笔记图片尚未读取完整，未写入残缺笔记。 ");
    const attachments: ExtractedAttachment[] = [];
    const limitations: string[] = [];
    let body = note.description;
    const media: {url: string; role: "image" | "video"}[] = this.settings.copyImages
      ? [...note.images.map(url => ({url, role: "image" as const})), ...(note.video ? [{url: note.video, role: "video" as const}] : [])]
      : [];
    for (const [index, asset] of media.entries()) {
      try {
        const url = new URL(asset.url);
        if (!/^https?:$/.test(url.protocol) || !/(^|\.)(xhscdn|rednotecdn)\.com$/.test(url.hostname) || url.username || url.password) throw new Error("unsupported media host");
        url.protocol = "https:";
        const bytes = await downloadXhsMedia(url.href, source);
        if (!bytes.length || bytes.length > 256 * 1024 * 1024) throw new Error("media size out of bounds");
        let extension = "";
        let mime = "";
        if (asset.role === "video" && bytes.subarray(4, 8).toString() === "ftyp") { extension = "mp4"; mime = "video/mp4"; }
        if (asset.role === "image") {
          if (bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255) { extension = "jpg"; mime = "image/jpeg"; }
          else if (bytes.subarray(0, 8).equals(Buffer.from([137,80,78,71,13,10,26,10]))) { extension = "png"; mime = "image/png"; }
          else if (bytes.subarray(0, 4).toString() === "RIFF" && bytes.subarray(8, 12).toString() === "WEBP") { extension = "webp"; mime = "image/webp"; }
          else if (bytes.subarray(0, 6).toString().match(/^GIF8[79]a$/)) { extension = "gif"; mime = "image/gif"; }
        }
        if (!extension) throw new Error("response was not a supported media file");
        const filename = `${asset.role}-${String(index + 1).padStart(3, "0")}.${extension}`;
        const file = path.join(outputDir, filename);
        await fs.writeFile(file, bytes);
        attachments.push({role: asset.role, path: file, filename, mime_type: mime, bytes: bytes.length});
        if (asset.role === "image") body += `\n\n![笔记图片 ${index + 1}](<attachments/${filename}>)`;
      } catch {
        limitations.push(asset.role === "video" ? "原视频未能下载；请通过原文链接观看。" : `第 ${index + 1} 张原图未能下载。`);
        if (asset.role === "image") body += `\n\n![原图（远程链接）](<${asset.url}>)`;
      }
    }
    if (this.settings.copyImages && !note.hasVideo && note.expectedImageCount && attachments.filter(a => a.role === "image").length < note.expectedImageCount) {
      throw new Error(`图片未全部下载（${attachments.filter(a => a.role === "image").length}/${note.expectedImageCount}），未写入残缺笔记，请重试。`);
    }
    if (note.hasVideo) {
      body += `\n\n[在小红书查看原视频](<${source}>)`;
      limitations.push(attachments.some(a => a.role === "video")
        ? "原视频已保存；未生成语音转写或画面解析。" : "这是视频笔记；正文为作者配文，未包含视频语音转写或画面解析。");
    }
    if (!this.settings.copyImages && (note.images.length || note.hasVideo)) limitations.push("已按设置跳过图片和媒体附件复制。 ");
    if (!note.description && !attachments.length) throw new Error("未取得可用正文或媒体，未写入空白笔记。 ");
    return {
      schema_version: 3, status: "completed", source, canonical_url: note.url,
      title: note.title, author: note.author, description: note.description, published_at: "",
      extracted_at: new Date().toISOString(), platform: "xiaohongshu",
      content_type: note.hasVideo ? "video" : "article", body_markdown: body,
      transcript_markdown: "", attachments,
      capture: {method: "xiaohongshu_browser_dom", core_status: "captured", provider_status: "not_needed",
        evidence_quality: "visible_note_dom", completeness: note.hasVideo ? "description_and_available_video" : "description_and_all_note_images"},
      limitations
    };
  }

  private async ensureFolder(folder: string): Promise<void> {
    const normalized = normalizePath(folder).replace(/^\/+|\/+$/g, "");
    if (!normalized) return;
    const parts = normalized.split("/");
    let current = "";
    for (const part of parts) {
      current = current ? `${current}/${part}` : part;
      if (!this.app.vault.getAbstractFileByPath(current)) await this.app.vault.createFolder(current);
    }
  }

  private async uniquePath(folder: string, filename: string): Promise<string> {
    const base = normalizePath(folder ? `${folder}/${filename}` : filename);
    if (!this.app.vault.getAbstractFileByPath(base)) return base;
    const extension = path.posix.extname(filename);
    const stem = filename.slice(0, filename.length - extension.length);
    for (let index = 2; index < 1000; index += 1) {
      const candidate = normalizePath(folder ? `${folder}/${stem} ${index}${extension}` : `${stem} ${index}${extension}`);
      if (!this.app.vault.getAbstractFileByPath(candidate)) return candidate;
    }
    throw new Error("Could not choose a unique note filename.");
  }

  private async importImages(result: ExtractResult, noteStem: string): Promise<string[]> {
    if (!this.settings.copyImages) return [];
    const images = result.attachments.filter((attachment) =>
      ["image", "frame", "decoration"].includes(attachment.role) && attachment.mime_type.startsWith("image/")
    );
    if (!images.length) return [];
    const folder = normalizePath(`${this.settings.attachmentFolder}/${sanitizeSegment(noteStem)}`);
    await this.ensureFolder(folder);
    const embeds: string[] = [];
    for (const [index, attachment] of images.entries()) {
      const source = await fs.readFile(attachment.path);
      const filename = sanitizeSegment(attachment.filename, `image-${index + 1}`);
      const target = await this.uniquePath(folder, filename);
      await this.app.vault.createBinary(target, source.buffer.slice(source.byteOffset, source.byteOffset + source.byteLength));
      embeds.push(`![[${target}]]`);
    }
    return embeds;
  }

  private async readOcrText(result: ExtractResult): Promise<string> {
    const parts: string[] = [];
    for (const attachment of result.attachments.filter((value) => value.role === "ocr")) {
      try {
        const value = stripOcrDocumentHeading(await fs.readFile(attachment.path, "utf8"));
        if (value) parts.push(value);
      } catch {
        result.limitations.push(`Could not import OCR text: ${attachment.filename}.`);
      }
    }
    return parts.join("\n\n");
  }

  private buildMarkdown(result: ExtractResult, imageEmbeds: string[], ocrText: string, layoutLink = "", mediaEmbeds: string[] = []): string {
    let body = result.body_markdown.trim();
    const usedEmbeds = new Set<string>();
    const images = result.attachments.filter((attachment) =>
      ["image", "frame", "decoration"].includes(attachment.role) && attachment.mime_type.startsWith("image/")
    );
    images.forEach((attachment, index) => {
      const destination = `(<attachments/${attachment.filename}>)`;
      // Match a Markdown image, never a prose URL; repeated occurrences remain in place.
      body = body.replace(/!\[[^\]]*\]\(<[^>]+>\)/g, (match) => {
        if (!match.endsWith(destination)) return match;
        const embed = imageEmbeds[index];
        if (embed) {
          usedEmbeds.add(embed);
          return embed;
        }
        return "[原文图片：未复制附件]";
      });
      // Complex source tables may contain HTML images.
      const htmlSource = `src="attachments/${attachment.filename}"`;
      if (body.includes(htmlSource)) {
        const embed = imageEmbeds[index];
        if (embed) {
          const target = embed.slice(3, -2);
          usedEmbeds.add(embed);
          body = body.split(htmlSource).join(`src="${this.app.vault.adapter.getResourcePath(target)}"`);
        } else {
          body = body.split(htmlSource).join('alt="原文图片：未复制附件"');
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
      ...(result.published_at ? [`published: ${yamlString(result.published_at)}`] : []),
      `created: ${yamlString(created)}`,
      ...(result.platform === "xiaohongshu" ? [] : [
        `description: ${yamlString(sourceDescriptionExcerpt(result.description))}`,
        `extracted: ${yamlString(result.extracted_at)}`,
        `platform: ${yamlString(result.platform)}`,
        `content_type: ${yamlString(result.content_type)}`,
        `extraction_method: ${yamlString(result.capture.method)}`
      ]),
      "---",
      "",
      ...(hasLeadingH1 ? [] : [`# ${result.title || "Untitled"}`, ""]),
      ...(layoutLink ? [layoutLink, ""] : []),
      body
    ];
    if (result.transcript_markdown.trim()) {
      lines.push("", "## Transcript", "", result.transcript_markdown.trim());
    }
    if (ocrText) {
      lines.push("", "> [!info]- 图片 OCR（机器识别，可能误读；以原图为准）",
        ...ocrText.split("\n").map((line) => `> ${line}`));
    }
    if (remainingEmbeds.length) {
      lines.push("", ...(result.platform === "xiaohongshu" ? [] : ["## Source images", ""]), remainingEmbeds.join("\n\n"));
    }
    if (mediaEmbeds.length) lines.push("", "## 原始媒体", "", mediaEmbeds.join("\n\n"));
    if (result.limitations.length) {
      lines.push("", "## Extraction limitations", "", ...result.limitations.map((value) => `- ${value}`));
    }
    return `${lines.join("\n").trim()}\n`;
  }

  private async importMedia(result: ExtractResult, noteStem: string): Promise<string[]> {
    if (!this.settings.copyImages) return [];
    const media = result.attachments.filter(a => (a.role === "video" || a.role === "audio") && /^(video|audio)\//.test(a.mime_type));
    if (!media.length) return [];
    const folder = normalizePath(`${this.settings.attachmentFolder}/${sanitizeSegment(noteStem)}`);
    await this.ensureFolder(folder);
    const embeds: string[] = [];
    for (const attachment of media) {
      const bytes = await fs.readFile(attachment.path);
      const target = await this.uniquePath(folder, sanitizeSegment(attachment.filename));
      await this.app.vault.createBinary(target, bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength));
      embeds.push(`![[${target}]]`);
    }
    return embeds;
  }

  private async importOriginalLayout(result: ExtractResult, noteStem: string, imageEmbeds: string[]): Promise<string> {
    const source = result.attachments.find((attachment) => attachment.role === "original_html");
    if (!source) return "";
    // Keep the same user-selected image-copy policy for the layout attachment.
    if (!this.settings.copyImages) return "";
    const folder = normalizePath(`${this.settings.attachmentFolder}/${sanitizeSegment(noteStem)}`);
    await this.ensureFolder(folder);
    let html = await fs.readFile(source.path, "utf8");
    const images = result.attachments.filter((attachment) =>
      ["image", "frame", "decoration"].includes(attachment.role) && attachment.mime_type.startsWith("image/")
    );
    images.forEach((attachment, index) => {
      const embed = imageEmbeds[index];
      if (!embed) return;
      const savedName = path.posix.basename(embed.slice(3, -2));
      html = html.split(`src="${attachment.filename}"`).join(`src="${encodeURIComponent(savedName)}"`);
    });
    const target = await this.uniquePath(folder, "原文排版.html");
    await this.app.vault.create(target, html);
    return `[[${target}|查看原文排版]]`;
  }

  private async writeResult(result: ExtractResult): Promise<TFile> {
    const folder = normalizePath(this.settings.destinationFolder).replace(/^\/+|\/+$/g, "");
    await this.ensureFolder(folder);
    const stem = sanitizeSegment(result.title);
    const imageEmbeds = await this.importImages(result, stem);
    const mediaEmbeds = await this.importMedia(result, stem);
    const ocrText = await this.readOcrText(result);
    const layoutLink = await this.importOriginalLayout(result, stem, imageEmbeds);
    const target = await this.uniquePath(folder, `${stem}.md`);
    return this.app.vault.create(target, this.buildMarkdown(result, imageEmbeds, ocrText, layoutLink, mediaEmbeds));
  }

  async loadSettings(): Promise<void> {
    this.settings = Object.assign({}, DEFAULT_SETTINGS, await this.loadData());
  }

  async saveSettings(): Promise<void> {
    await this.saveData(this.settings);
  }
}

class ContentIntakeSettingTab extends PluginSettingTab {
  constructor(app: App, private readonly plugin: ContentIntakePlugin) {
    super(app, plugin);
  }

  display(): void {
    const { containerEl } = this;
    containerEl.empty();
    containerEl.createEl("h2", { text: "Content Intake" });
    containerEl.createEl("p", {
      text: "The extractor preserves source content. It does not generate summaries, tags, recommendations, or archive records."
    });

    new Setting(containerEl)
      .setName("Python executable")
      .setDesc("Use python3 unless your extraction environment has a different executable.")
      .addText((text) => text.setValue(this.plugin.settings.pythonPath).onChange(async (value) => {
        this.plugin.settings.pythonPath = value.trim() || "python3";
        await this.plugin.saveSettings();
      }));

    new Setting(containerEl)
      .setName("Extractor path")
      .setDesc("Leave empty to use the bundled runtime/extract_content.py inside this plugin folder.")
      .addText((text) => text.setPlaceholder("Automatic").setValue(this.plugin.settings.extractorPath).onChange(async (value) => {
        this.plugin.settings.extractorPath = value.trim();
        await this.plugin.saveSettings();
      }));

    new Setting(containerEl)
      .setName("Provider credential file")
      .setDesc("Optional env file for AnySearch/Tavily fallback. The plugin never copies keys into notes.")
      .addText((text) => text.setValue(this.plugin.settings.providerEnvFile).onChange(async (value) => {
        this.plugin.settings.providerEnvFile = value.trim();
        await this.plugin.saveSettings();
      }));

    new Setting(containerEl)
      .setName("Fallback provider")
      .setDesc("Providers run only when normal extraction returns too little source text.")
      .addDropdown((dropdown) => dropdown
        .addOptions({ auto: "Automatic", anysearch: "AnySearch", tavily: "Tavily", off: "Disabled" })
        .setValue(this.plugin.settings.providerMode)
        .onChange(async (value) => {
          this.plugin.settings.providerMode = value as ProviderMode;
          await this.plugin.saveSettings();
        }));

    new Setting(containerEl)
      .setName("Destination folder")
      .addText((text) => text.setValue(this.plugin.settings.destinationFolder).onChange(async (value) => {
        this.plugin.settings.destinationFolder = value.trim();
        await this.plugin.saveSettings();
      }));

    new Setting(containerEl)
      .setName("Attachment folder")
      .addText((text) => text.setValue(this.plugin.settings.attachmentFolder).onChange(async (value) => {
        this.plugin.settings.attachmentFolder = value.trim();
        await this.plugin.saveSettings();
      }));

    new Setting(containerEl)
      .setName("Copy extracted images")
      .addToggle((toggle) => toggle.setValue(this.plugin.settings.copyImages).onChange(async (value) => {
        this.plugin.settings.copyImages = value;
        await this.plugin.saveSettings();
      }));

    new Setting(containerEl)
      .setName("Open note after extraction")
      .addToggle((toggle) => toggle.setValue(this.plugin.settings.openAfterExtract).onChange(async (value) => {
        this.plugin.settings.openAfterExtract = value;
        await this.plugin.saveSettings();
      }));
  }
}

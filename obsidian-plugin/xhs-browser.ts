import { App, Modal } from "obsidian";

export interface BrowserNote {
  url: string;
  title: string;
  description: string;
  author: string;
  dateText: string;
  images: string[];
  video: string;
  hasVideo: boolean;
  expectedImageCount?: number;
  mediaComplete?: boolean;
}

export function normalizeXhsSource(source: string): string {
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
    } catch { break; }
  }
  return source;
}

export function xhsNoteId(source: string): string {
  try {
    const url = new URL(normalizeXhsSource(source));
    if (url.username || url.password) return "";
    if (url.protocol !== "https:" || !/(^|\.)(xiaohongshu|rednote)\.com$/.test(url.hostname)) return "";
    return url.pathname.match(/^\/(?:explore|discovery\/item)\/([a-zA-Z0-9_-]+)\/?$/)?.[1] || "";
  } catch { return ""; }
}

export function isXhsSource(source: string): boolean {
  if (xhsNoteId(source)) return true;
  try {
    const url = new URL(source);
    return /^https?:$/.test(url.protocol) && /(^|\.)xhslink\.(com|cn)$/.test(url.hostname) && !url.username && !url.password;
  } catch { return false; }
}

// Self-contained: serialized into the isolated page; reads only note content DOM.
export function readXhsNote(): BrowserNote | null {
  if (!/(^|\.)(xiaohongshu|rednote)\.com$/.test(location.hostname)) return null;
  const container = document.getElementById("noteContainer");
  const title = document.getElementById("detail-title");
  const description = document.getElementById("detail-desc");
  if (!container || !title || !description || !container.contains(title) || !container.contains(description)) return null;
  const mediaUrl = (value: string): string => {
    try {
      const url = new URL(value, location.href);
      if (!value || !/^https?:$/.test(url.protocol) || !/(^|\.)(xhscdn|rednotecdn)\.com$/.test(url.hostname) || url.username || url.password || (url.port && url.port !== "443")) return "";
      url.protocol = "https:";
      return url.href;
    } catch { return ""; }
  };
  const meta = (name: string): string[] => Array.from(document.querySelectorAll<HTMLMetaElement>(`meta[property="${name}"]`))
    .map(el => mediaUrl(el.content)).filter(Boolean);
  const candidates: {url: string; index: number; order: number}[] = [];
  const addImage = (value: string, el: Element): void => {
    const url = mediaUrl(value);
    if (!url) return;
    const slide = el.closest("[data-swiper-slide-index], [data-index]");
    const rawIndex = slide?.getAttribute("data-swiper-slide-index") ?? slide?.getAttribute("data-index");
    const index = rawIndex != null && /^\d+$/.test(rawIndex) ? Number(rawIndex) : Number.MAX_SAFE_INTEGER;
    candidates.push({url, index, order: candidates.length});
  };
  container.querySelectorAll<HTMLImageElement>(".media-container img:not(.avatar-item), .note-slider img:not(.avatar-item)")
    .forEach(img => addImage(img.currentSrc || img.getAttribute("src") || img.getAttribute("data-src") || "", img));
  container.querySelectorAll<HTMLElement>(".media-container [style], .note-slider [style]").forEach(el => {
    const match = el.style.backgroundImage.match(/^url\(["']?(.*?)["']?\)$/);
    if (match) addImage(match[1], el);
  });
  candidates.sort((a, b) => a.index - b.index || a.order - b.order);
  const images: string[] = [];
  const keys = new Set<string>();
  for (const item of candidates) {
    // The carousel clones its first/last slides. Different sizing URLs can also
    // reference the same image; deduplicate by source image ID, not signed URL.
    const parsed = new URL(item.url);
    const key = parsed.pathname.split("/").pop()?.split("!")[0] || item.url;
    if (!keys.has(key)) { keys.add(key); images.push(item.url); }
  }
  const video = container.querySelector<HTMLVideoElement>("video");
  const hasVideo = !!video || container.getAttribute("data-type") === "video";
  const fraction = container.querySelector(".media-container .fraction, .note-slider .fraction")?.textContent || "";
  const declaredCount = Number(fraction.match(/\d+\s*\/\s*(\d+)/)?.[1] || 0);
  // Metadata is only a cover fallback for video. Never scan the whole page for
  // images: logos, avatars, comments and recommendations are not note content.
  if (hasVideo && !images.length) {
    const cover = meta("og:image").filter(url => !/avatar|logo|static/i.test(new URL(url).hostname + new URL(url).pathname)).pop();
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
    mediaComplete: hasVideo || (images.length > 0 && images.length >= expectedImageCount)
  };
}

interface GuestView extends HTMLElement {
  executeJavaScript(code: string): Promise<unknown>;
  stop(): void;
}

export class XhsBrowserModal extends Modal {
  private guest?: GuestView;
  private timer?: number;
  private done = false;
  private reading = false;
  private started = 0;
  private previous = "";
  private statusEl?: HTMLElement;

  constructor(app: App, private source: string, private finish: (note: BrowserNote | null) => void) { super(app); }

  onOpen(): void {
    this.modalEl.addClass("content-intake-browser-modal");
    this.modalEl.style.width = "min(1100px, 94vw)";
    this.contentEl.createEl("h2", {text: "加载小红书笔记"});
    this.statusEl = this.contentEl.createEl("p", {text: "正文显示后自动继续保存。若网页要求登录或验证，请在这里自行完成。"});
    const guest = document.createElement("webview") as GuestView;
    guest.setAttribute("partition", "content-intake-xhs"); // In-memory, separate from the Vault and Chrome.
    guest.setAttribute("webpreferences", "contextIsolation=yes,sandbox=yes,nodeIntegration=no");
    guest.style.cssText = "display:flex;width:100%;height:65vh;border:1px solid var(--background-modifier-border);";
    this.guest = guest;
    this.started = Date.now();
    guest.addEventListener("dom-ready", () => { void this.inspect(); });
    guest.addEventListener("did-fail-load", (event: Event) => {
      const failure = event as Event & {isMainFrame?: boolean;errorCode?: number};
      if (failure.isMainFrame && failure.errorCode !== -3 && this.statusEl) this.statusEl.setText("网页加载失败，可关闭后重试；未保存空白笔记。");
    });
    this.contentEl.appendChild(guest);
    guest.setAttribute("src", normalizeXhsSource(this.source));
    const cancel = this.contentEl.createEl("button", {text: "取消"});
    cancel.style.marginTop = "12px";
    cancel.addEventListener("click", () => this.close());
    this.timer = window.setInterval(() => { void this.inspect(); }, 1000);
  }

  private async inspect(): Promise<void> {
    if (this.done || this.reading || !this.guest) return;
    if (Date.now() - this.started > 180000) {
      if (this.statusEl) this.statusEl.setText("仍未读到笔记正文。请关闭窗口，确认原链接可访问后重试。");
      if (this.timer) window.clearInterval(this.timer);
      return;
    }
    this.reading = true;
    try {
      const note = await this.guest.executeJavaScript(`(${readXhsNote.toString()})()`) as BrowserNote | null;
      const expected = xhsNoteId(this.source);
      if (!note || !xhsNoteId(note.url) || (expected && xhsNoteId(note.url) !== expected) || !note.title || (!note.description && !note.images.length && !note.video)) return;
      if (note.mediaComplete === false) {
        this.previous = "";
        this.statusEl?.setText(`正在读取笔记图片（${note.images.length}/${note.expectedImageCount || "待确认"}），图片齐全后才会保存。`);
        return;
      }
      const signature = JSON.stringify(note);
      if (signature !== this.previous) { this.previous = signature; return; }
      this.done = true;
      this.finish(note);
      this.close();
    } catch { /* dom-ready and the next bounded poll handle navigation. */ }
    finally { this.reading = false; }
  }

  onClose(): void {
    if (this.timer) window.clearInterval(this.timer);
    this.guest?.remove();
    this.contentEl.empty();
    if (!this.done) { this.done = true; this.finish(null); }
  }
}

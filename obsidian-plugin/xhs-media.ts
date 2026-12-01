import { get } from "node:https";

const MAX_MEDIA_BYTES = 256 * 1024 * 1024;
const DOWNLOAD_TIMEOUT_MS = 90000;

// Use a bounded stream: a stalled or oversized video must not block note saving.
export function downloadXhsMedia(sourceUrl: string, referer: string, redirects = 0): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    let url: URL;
    try {
      url = new URL(sourceUrl);
      if (!/^https?:$/.test(url.protocol) || !/(^|\.)(xhscdn|rednotecdn)\.com$/.test(url.hostname) || url.username || url.password || (url.port && url.port !== "443")) {
        throw new Error("unsupported media host");
      }
      url.protocol = "https:";
    } catch (error) { reject(error); return; }
    let settled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (error?: Error, bytes?: Buffer): void => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      if (error) reject(error); else resolve(bytes!);
    };
    const request = get(url, {headers: {Referer: referer}}, response => {
      const status = response.statusCode || 0;
      if ([301, 302, 303, 307, 308].includes(status) && response.headers.location) {
        response.resume();
        if (redirects >= 3) { finish(new Error("too many media redirects")); return; }
        if (timer) clearTimeout(timer);
        downloadXhsMedia(new URL(response.headers.location, url).href, referer, redirects + 1)
          .then(bytes => finish(undefined, bytes), error => finish(error));
        return;
      }
      if (status !== 200) { response.resume(); finish(new Error(`HTTP ${status}`)); return; }
      const expected = Number(response.headers["content-length"] || 0);
      if (expected > MAX_MEDIA_BYTES) {
        response.destroy(); finish(new Error("media exceeds 256 MB")); return;
      }
      let size = 0;
      const chunks: Buffer[] = [];
      response.on("data", (chunk: Buffer) => {
        size += chunk.length;
        if (size > MAX_MEDIA_BYTES) {
          response.destroy(); finish(new Error("media exceeds 256 MB")); return;
        }
        chunks.push(chunk);
      });
      response.on("end", () => {
        if (!size || (expected > 0 && expected !== size)) { finish(new Error("incomplete media download")); return; }
        finish(undefined, Buffer.concat(chunks, size));
      });
      response.on("aborted", () => finish(new Error("media download aborted")));
      response.on("error", error => finish(error));
    });
    request.on("error", error => finish(error));
    timer = setTimeout(() => {
      request.destroy();
      finish(new Error("media download timed out"));
    }, DOWNLOAD_TIMEOUT_MS);
  });
}

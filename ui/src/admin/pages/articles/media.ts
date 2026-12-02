import type { ArticleAttachment, ArticleRecord } from "../../lib/types";

export function formatTime(raw: number | undefined): string {
  const value = Number(raw || 0);
  if (!value) return "";
  const ms = value > 1e11 ? value : value * 1000;
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function stateLabel(state: string | undefined): { text: string; cls: string } | null {
  const upper = String(state || "").toUpperCase();
  if (!upper || upper === "PUBLISHED" || upper === "NORMAL") return null;
  if (upper === "AUDITING" || upper === "REVIEWING") return { text: "审核中", cls: "ed-tag--gold" };
  if (upper === "REJECTED" || upper === "BLOCKED") return { text: "未通过", cls: "ed-tag--err" };
  return { text: upper, cls: "ed-tag--muted" };
}

export function normalizeResourcePath(raw: string | undefined): string {
  const text = String(raw || "").trim();
  if (!text) return "";
  if (/^https?:\/\//i.test(text)) {
    try {
      return new URL(text).pathname;
    } catch {
      return text.split("?")[0];
    }
  }
  return text.split("?")[0];
}

export function isVideoPath(raw: string | undefined): boolean {
  const path = normalizeResourcePath(raw).toLowerCase();
  return /\.(mp4|webm|mov|m4v|mkv)$/.test(path);
}

export function isVideoAttachment(att: ArticleAttachment): boolean {
  const type = String(att.attachmentType || "").toUpperCase();
  return type.includes("VIDEO") || isVideoPath(att.resource);
}

export function resolveMediaSrc(att: ArticleAttachment): string {
  if (att.previewUrl) return att.previewUrl;
  if (att.resource && /^https?:\/\//i.test(att.resource)) return att.resource;
  return "";
}

export function resolvePreviewImage(att: ArticleAttachment): string {
  if (att.previewUrl) return att.previewUrl;
  if (isVideoAttachment(att)) {
    if (att.cover && /^https?:\/\//i.test(att.cover)) return att.cover;
    return "";
  }
  return resolveMediaSrc(att);
}

export function resolveCardCover(item: ArticleRecord): string {
  if (item.cover?.resource && /^https?:\/\//i.test(item.cover.resource) && !isVideoPath(item.cover.resource)) {
    return item.cover.resource;
  }
  for (const att of item.attachments || []) {
    const img = resolvePreviewImage(att);
    if (img) return img;
  }
  return "";
}

const INLINE_MEDIA_RE = /!\[([^\]]*)\]\(([^)\s]+)\)/g;

export function cleanArticlePreview(raw: string | undefined): string {
  const text = String(raw || "");
  if (!text) return "";
  return text
    .replace(INLINE_MEDIA_RE, (_m, alt: string, path: string) => {
      const upperAlt = String(alt || "").toUpperCase();
      if (upperAlt.startsWith("VIDEO") || upperAlt.startsWith("SHORT_VIDEO") || isVideoPath(path)) {
        return "[视频]";
      }
      return "[图片]";
    })
    .replace(/\n{2,}/g, "\n")
    .trim();
}

export type ContentBlock =
  | { kind: "text"; text: string }
  | { kind: "image"; src: string; alt: string }
  | { kind: "video"; src: string; poster?: string; alt: string };

export function parseArticleDetailMedia(article: ArticleRecord): {
  blocks: ContentBlock[];
  remainingAttachments: ArticleAttachment[];
} {
  const attachments = Array.isArray(article.attachments) ? article.attachments : [];
  const byPath = new Map<string, ArticleAttachment>();
  for (const att of attachments) {
    const key = normalizeResourcePath(att.resource);
    if (key && !byPath.has(key)) byPath.set(key, att);
  }

  const rawContent = article.content || article.summary || "";
  const blocks: ContentBlock[] = [];
  const renderedPaths = new Set<string>();

  let lastIndex = 0;
  for (const match of rawContent.matchAll(INLINE_MEDIA_RE)) {
    const idx = match.index ?? 0;
    if (idx > lastIndex) {
      const chunk = rawContent.slice(lastIndex, idx).replace(/^\n+|\n+$/g, "");
      if (chunk.trim()) blocks.push({ kind: "text", text: chunk });
    }
    const alt = String(match[1] || "");
    const rawPath = String(match[2] || "");
    const normPath = normalizeResourcePath(rawPath);
    const matched = byPath.get(normPath);
    const isVideo =
      alt.toUpperCase().startsWith("VIDEO") ||
      alt.toUpperCase().startsWith("SHORT_VIDEO") ||
      isVideoPath(rawPath) ||
      (matched ? isVideoAttachment(matched) : false);
    const signedUrl = matched
      ? resolveMediaSrc(matched)
      : /^https?:\/\//i.test(rawPath)
        ? rawPath
        : "";

    if (signedUrl) {
      if (normPath) renderedPaths.add(normPath);
      if (isVideo) {
        blocks.push({
          kind: "video",
          src: signedUrl,
          poster: matched?.cover && /^https?:\/\//i.test(matched.cover) ? matched.cover : undefined,
          alt: alt || "帖子视频",
        });
      } else {
        blocks.push({ kind: "image", src: signedUrl, alt: alt || "帖子图片" });
      }
    } else {
      blocks.push({ kind: "text", text: isVideo ? "[视频]" : "[图片]" });
    }
    lastIndex = idx + match[0].length;
  }

  if (lastIndex < rawContent.length) {
    const tail = rawContent.slice(lastIndex).replace(/^\n+|\n+$/g, "");
    if (tail.trim()) blocks.push({ kind: "text", text: tail });
  }

  const remainingAttachments = attachments.filter((att) => {
    const key = normalizeResourcePath(att.resource);
    return !key || !renderedPaths.has(key);
  });

  return { blocks, remainingAttachments };
}

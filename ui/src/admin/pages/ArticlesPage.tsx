import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Plus, RefreshCw, Search, SlidersHorizontal } from "lucide-react";
import { AreaStrip, EdButton } from "../components/EditorialPrimitives";
import {
  apiReq,
  apiUpload,
  applyAreaOrder,
  consumePendingArticleTarget,
  saveAreaOrder,
  type AreaItem,
} from "../lib/api";
import { useApp } from "../lib/context";
import {
  errorMessage,
  type AreasListResponse,
  type ArticleAttachment,
  type ArticleChannel,
  type ArticleCommentsResponse,
  type ArticleDetailResponse,
  type ArticleEditorState,
  type ArticleRecord,
  type ArticleRepliesResponse,
  type ArticleSection,
  type ArticleSectionsResponse,
  type ArticleUploadImageResponse,
  type ArticlesListResponse,
  type ChannelsListResponse,
  type CommentRecord,
} from "../lib/types";
import { ArticleCardGrid } from "./articles/ArticleCardGrid";
import { ArticleDetailSheet } from "./articles/ArticleDetailSheet";
import { ArticleEditorSheet, SectionManagerSheet } from "./articles/ArticleEditorSheet";
import { resolvePreviewImage } from "./articles/media";

export function ArticlesPage() {
  const { setStatus, toast, confirm, navigate } = useApp();
  const searchId = useId();

  const [areas, setAreas] = useState<AreaItem[]>([]);
  const [currentArea, setCurrentArea] = useState("");
  const [channels, setChannels] = useState<ArticleChannel[]>([]);
  const [currentChannel, setCurrentChannel] = useState("");
  const [sections, setSections] = useState<ArticleSection[]>([]);
  const [sectionId, setSectionId] = useState<number>(0);

  const [articles, setArticles] = useState<ArticleRecord[]>([]);
  const [selfUid, setSelfUid] = useState("");
  const [nextCursor, setNextCursor] = useState(0);
  const [nextCursorState, setNextCursorState] = useState("");
  const [hasMore, setHasMore] = useState(false);
  const [loadingChannels, setLoadingChannels] = useState(false);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [keyword, setKeyword] = useState("");

  // Detail & comments drawer
  const [detailArticle, setDetailArticle] = useState<ArticleRecord | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [comments, setComments] = useState<CommentRecord[]>([]);
  const [commentCount, setCommentCount] = useState(0);
  const [commentNextCursor, setCommentNextCursor] = useState(0);
  const [commentHasMore, setCommentHasMore] = useState(false);
  const [commentsLoading, setCommentsLoading] = useState(false);
  const [commentText, setCommentText] = useState("");
  const [commentImages, setCommentImages] = useState<ArticleAttachment[]>([]);
  const [replyTarget, setReplyTarget] = useState<CommentRecord | null>(null);
  const [uploadingCommentImg, setUploadingCommentImg] = useState(false);
  const [submittingComment, setSubmittingComment] = useState(false);
  const [loadingRepliesFor, setLoadingRepliesFor] = useState<Record<string, boolean>>({});

  // Create / Edit drawer
  const [editor, setEditor] = useState<ArticleEditorState | null>(null);
  const [uploadingEditorImg, setUploadingEditorImg] = useState(false);
  const [submittingEditor, setSubmittingEditor] = useState(false);

  // Section management drawer
  const [sectionSheetOpen, setSectionSheetOpen] = useState(false);
  const [sectionDrafts, setSectionDrafts] = useState<Record<number, string>>({});
  const [newSectionName, setNewSectionName] = useState("");

  const listSeqRef = useRef(0);
  const channelSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const commentsSeqRef = useRef(0);
  const editorSeqRef = useRef(0);
  const activeDetailIdRef = useRef<string | null>(null);
  const viewScopeRef = useRef({ area: currentArea, channel: currentChannel, sectionId });
  viewScopeRef.current = { area: currentArea, channel: currentChannel, sectionId };
  const objectUrlsRef = useRef<string[]>([]);

  const trackObjectUrl = useCallback((url: string) => {
    objectUrlsRef.current.push(url);
    return url;
  }, []);

  useEffect(() => {
    return () => {
      for (const url of objectUrlsRef.current) {
        URL.revokeObjectURL(url);
      }
      objectUrlsRef.current = [];
    };
  }, []);

  const sectionNameMap = useMemo(() => {
    const map = new Map<number, string>();
    for (const sec of sections) map.set(sec.id, sec.name);
    return map;
  }, [sections]);

  const loadArticles = useCallback(
    async (
      area: string,
      channel: string,
      secId: number,
      opts?: { append?: boolean; cursor?: number; cursorState?: string }
    ) => {
      if (!area || !channel) {
        setArticles([]);
        setHasMore(false);
        setNextCursor(0);
        setNextCursorState("");
        return;
      }
      const append = !!opts?.append;
      const seq = ++listSeqRef.current;
      if (append) setLoadingMore(true);
      else setLoadingList(true);
      try {
        const params = new URLSearchParams({
          area,
          channel,
          section_id: String(secId),
          cursor: String(opts?.cursor || 0),
        });
        if (opts?.cursorState) params.set("cursor_state", opts.cursorState);
        const res = await apiReq<ArticlesListResponse>(`/admin/api/articles?${params.toString()}`);
        if (seq !== listSeqRef.current) return;
        if (typeof res.selfUid === "string" && res.selfUid) setSelfUid(res.selfUid);
        const incoming = Array.isArray(res.items) ? res.items : [];
        setArticles((prev) => {
          if (!append) return incoming;
          const seen = new Set(prev.map((x) => x.articleId));
          return [...prev, ...incoming.filter((x) => !seen.has(x.articleId))];
        });
        setNextCursor(Number(res.nextCursor || 0));
        setNextCursorState(String(res.nextCursorState || ""));
        setHasMore(Boolean(res.hasMore));
        setStatus(`帖子 ${append ? "已加载更多" : `${incoming.length} 篇`}`, "success");
      } catch (e: unknown) {
        if (seq !== listSeqRef.current) return;
        if (!append) setArticles([]);
        toast(errorMessage(e, "加载帖子失败"), "error");
        setStatus("帖子加载失败", "error");
      } finally {
        if (seq === listSeqRef.current) {
          setLoadingList(false);
          setLoadingMore(false);
        }
      }
    },
    [setStatus, toast]
  );

  const loadSections = useCallback(async (area: string, channel: string) => {
    if (!area || !channel) {
      setSections([]);
      return;
    }
    try {
      const res = await apiReq<ArticleSectionsResponse>(
        `/admin/api/articles/sections?area=${encodeURIComponent(area)}&channel=${encodeURIComponent(channel)}`
      );
      const list = Array.isArray(res.sections) ? res.sections : [];
      setSections(list);
      setSectionDrafts(Object.fromEntries(list.map((s) => [s.id, s.name])));
    } catch {
      setSections([]);
    }
  }, []);

  const loadChannelsForArea = useCallback(
    async (area: string, preferredChannel?: string) => {
      if (!area) {
        setChannels([]);
        setCurrentChannel("");
        setSections([]);
        setArticles([]);
        return;
      }
      const seq = ++channelSeqRef.current;
      setLoadingChannels(true);
      try {
        const res = await apiReq<ChannelsListResponse>(`/admin/api/channels?area=${encodeURIComponent(area)}`);
        if (seq !== channelSeqRef.current) return;
        const all = Array.isArray(res.channels) ? res.channels : [];
        const artChannels: ArticleChannel[] = all
          .filter((c) => String(c.type || "").toUpperCase() === "ARTICLE")
          .map((c) => ({
            id: c.id,
            name: c.name || c.id,
            group: c.group,
            type: String(c.type || "ARTICLE"),
            secret: c.secret,
          }));
        setChannels(artChannels);
        const target =
          (preferredChannel && artChannels.some((c) => c.id === preferredChannel) && preferredChannel) ||
          artChannels[0]?.id ||
          "";
        setCurrentChannel(target);
        setSectionId(0);
        viewScopeRef.current = { area, channel: target, sectionId: 0 };
        setKeyword("");
        if (target) {
          await Promise.all([loadSections(area, target), loadArticles(area, target, 0)]);
        } else {
          setSections([]);
          setArticles([]);
          setHasMore(false);
          setStatus("当前域暂无帖子频道", "neutral");
        }
      } catch (e: unknown) {
        if (seq !== channelSeqRef.current) return;
        toast(errorMessage(e, "加载频道失败"), "error");
      } finally {
        if (seq === channelSeqRef.current) setLoadingChannels(false);
      }
    },
    [loadArticles, loadSections, setStatus, toast]
  );

  const loadAll = useCallback(async () => {
    try {
      const pending = consumePendingArticleTarget();
      const res = await apiReq<AreasListResponse>("/admin/api/areas");
      const ordered = applyAreaOrder<AreaItem>(res.areas || []);
      setAreas(ordered);
      const nextArea =
        (pending?.area && ordered.some((a) => a.id === pending.area) && pending.area) ||
        (currentArea && ordered.some((a) => a.id === currentArea) && currentArea) ||
        ordered[0]?.id ||
        "";
      setCurrentArea(nextArea);
      if (nextArea) {
        await loadChannelsForArea(nextArea, pending?.channel || currentChannel);
      }
    } catch (e: unknown) {
      toast(errorMessage(e, "加载域列表失败"), "error");
    }
  }, [currentArea, currentChannel, loadChannelsForArea, toast]);

  useEffect(() => {
    void loadAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleSelectChannel = async (channelId: string, btn?: HTMLButtonElement | null) => {
    if (btn) btn.scrollIntoView({ block: "nearest", inline: "nearest" });
    viewScopeRef.current = { area: currentArea, channel: channelId, sectionId: 0 };
    setCurrentChannel(channelId);
    setSectionId(0);
    setKeyword("");
    await Promise.all([loadSections(currentArea, channelId), loadArticles(currentArea, channelId, 0)]);
  };

  const handleSelectSection = async (nextSec: number) => {
    viewScopeRef.current = { area: currentArea, channel: currentChannel, sectionId: nextSec };
    setSectionId(nextSec);
    await loadArticles(currentArea, currentChannel, nextSec);
  };

  const closeDetail = useCallback(() => {
    detailSeqRef.current += 1;
    commentsSeqRef.current += 1;
    activeDetailIdRef.current = null;
    setDetailArticle(null);
    setDetailLoading(false);
    setCommentsLoading(false);
    setUploadingCommentImg(false);
    setSubmittingComment(false);
    setComments([]);
    setCommentHasMore(false);
    setCommentNextCursor(0);
    setReplyTarget(null);
    setLoadingRepliesFor({});
  }, []);

  const loadComments = useCallback(
    async (
      area: string,
      channel: string,
      articleId: string,
      opts?: { append?: boolean; cursor?: number; detailSeq?: number }
    ) => {
      const append = !!opts?.append;
      const targetDetailSeq = opts?.detailSeq ?? detailSeqRef.current;
      const seq = ++commentsSeqRef.current;
      setCommentsLoading(true);
      try {
        const params = new URLSearchParams({
          area,
          channel,
          cursor: String(opts?.cursor || 0),
          page_size: "30",
        });
        const res = await apiReq<ArticleCommentsResponse>(
          `/admin/api/articles/${encodeURIComponent(articleId)}/comments?${params.toString()}`
        );
        if (seq !== commentsSeqRef.current || targetDetailSeq !== detailSeqRef.current) return;
        if (typeof res.selfUid === "string" && res.selfUid) setSelfUid(res.selfUid);
        const incoming = Array.isArray(res.items) ? res.items : [];
        setComments((prev) => {
          if (!append) return incoming;
          const seen = new Set(prev.map((c) => c.commentId));
          return [...prev, ...incoming.filter((c) => !seen.has(c.commentId))];
        });
        setCommentCount(Number(res.commentCount || incoming.length));
        setCommentNextCursor(Number(res.nextCursor || 0));
        setCommentHasMore(Boolean(res.hasMore));
      } catch (e: unknown) {
        if (seq !== commentsSeqRef.current || targetDetailSeq !== detailSeqRef.current) return;
        toast(errorMessage(e, "加载评论失败"), "error");
      } finally {
        if (seq === commentsSeqRef.current && targetDetailSeq === detailSeqRef.current) {
          setCommentsLoading(false);
        }
      }
    },
    [toast]
  );

  const openDetail = async (item: ArticleRecord) => {
    const detailSeq = ++detailSeqRef.current;
    activeDetailIdRef.current = item.articleId;
    setDetailArticle(item);
    setComments([]);
    setCommentCount(item.commentCount || 0);
    setCommentNextCursor(0);
    setCommentHasMore(false);
    setCommentText("");
    setCommentImages([]);
    setReplyTarget(null);
    setUploadingCommentImg(false);
    setSubmittingComment(false);
    setLoadingRepliesFor({});
    setDetailLoading(true);
    try {
      const [detailRes] = await Promise.all([
        apiReq<ArticleDetailResponse>(
          `/admin/api/articles/${encodeURIComponent(item.articleId)}?area=${encodeURIComponent(currentArea)}&channel=${encodeURIComponent(currentChannel)}`
        ),
        loadComments(currentArea, currentChannel, item.articleId, { detailSeq }),
      ]);
      if (detailSeq !== detailSeqRef.current) return;
      if (detailRes.selfUid) setSelfUid(String(detailRes.selfUid));
      if (detailRes.article) setDetailArticle(detailRes.article);
    } catch (e: unknown) {
      if (detailSeq !== detailSeqRef.current) return;
      toast(errorMessage(e, "加载帖子详情失败"), "error");
    } finally {
      if (detailSeq === detailSeqRef.current) {
        setDetailLoading(false);
      }
    }
  };

  const toggleLikeArticle = async (item: ArticleRecord) => {
    const nextLiked = !item.liked;
    try {
      await apiReq(`/admin/api/articles/${encodeURIComponent(item.articleId)}/like`, {
        method: "POST",
        body: JSON.stringify({ area: currentArea, channel: currentChannel, liked: nextLiked }),
      });
      const patchItem = (a: ArticleRecord) =>
        a.articleId === item.articleId
          ? { ...a, liked: nextLiked, likeCount: Math.max(0, (a.likeCount || 0) + (nextLiked ? 1 : -1)) }
          : a;
      setArticles((prev) => prev.map(patchItem));
      setDetailArticle((prev) => (prev ? patchItem(prev) : prev));
    } catch (e: unknown) {
      toast(errorMessage(e, "点赞操作失败"), "error");
    }
  };

  const deleteArticle = async (item: ArticleRecord) => {
    const ok = await confirm("删除帖子", `确认删除帖子「${item.title || item.articleId}」？此操作不可撤销。`, {
      okText: "确认删除",
      danger: true,
    });
    if (!ok) return;
    const articleId = item.articleId;
    const area = currentArea;
    const channel = currentChannel;
    const targetDetailSeq = activeDetailIdRef.current === articleId ? detailSeqRef.current : -1;
    try {
      await apiReq(`/admin/api/articles/${encodeURIComponent(articleId)}`, {
        method: "DELETE",
        body: JSON.stringify({ area, channel }),
      });
      toast("帖子已删除", "warning");
      setArticles((prev) => prev.filter((a) => a.articleId !== articleId));
      if (
        (targetDetailSeq !== -1 && targetDetailSeq === detailSeqRef.current) ||
        activeDetailIdRef.current === articleId
      ) {
        closeDetail();
      }
    } catch (e: unknown) {
      toast(errorMessage(e, "删除帖子失败"), "error");
    }
  };

  const closeEditor = useCallback(() => {
    editorSeqRef.current += 1;
    setEditor(null);
    setSubmittingEditor(false);
    setUploadingEditorImg(false);
  }, []);

  const openCreateEditor = () => {
    if (!currentArea || !currentChannel) {
      toast("请先选择一个帖子频道", "warning");
      return;
    }
    editorSeqRef.current += 1;
    setSubmittingEditor(false);
    setUploadingEditorImg(false);
    setEditor({
      mode: "create",
      title: "",
      content: "",
      sectionId: sectionId > 0 ? String(sectionId) : "0",
      showCover: true,
      coverIndex: 0,
      attachments: [],
    });
  };

  const canEditArticle = useCallback(
    (item: ArticleRecord | null | undefined): boolean => {
      if (!item) return false;
      if (typeof item.canEdit === "boolean") return item.canEdit;
      return Boolean(selfUid && item.authorUid && item.authorUid === selfUid);
    },
    [selfUid]
  );

  const openEditEditor = async (item: ArticleRecord) => {
    if (!canEditArticle(item)) {
      toast("仅支持编辑 Bot 自己发布的帖子", "warning");
      return;
    }
    const seq = ++editorSeqRef.current;
    try {
      const res = await apiReq<ArticleDetailResponse>(
        `/admin/api/articles/${encodeURIComponent(item.articleId)}?area=${encodeURIComponent(currentArea)}&channel=${encodeURIComponent(currentChannel)}`
      );
      if (seq !== editorSeqRef.current) return;
      const full = res.article || item;
      const atts: ArticleAttachment[] = Array.isArray(full.attachments)
        ? full.attachments.map((att) => ({ ...att, previewUrl: resolvePreviewImage(att) }))
        : [];
      let coverIdx = 0;
      if (full.cover?.resource && atts.length > 0) {
        const hit = atts.findIndex((a) => a.resource === full.cover?.resource);
        if (hit >= 0) coverIdx = hit;
      }
      setSubmittingEditor(false);
      setUploadingEditorImg(false);
      setEditor({
        mode: "edit",
        articleId: full.articleId,
        title: full.title || "",
        content: full.content || "",
        sectionId: String(full.sectionId || 0),
        showCover: full.showCover !== false,
        coverIndex: coverIdx,
        attachments: atts,
      });
    } catch (e: unknown) {
      if (seq !== editorSeqRef.current) return;
      toast(errorMessage(e, "读取原帖详情失败"), "error");
    }
  };

  const uploadImages = async (
    files: FileList | null,
    onDone: (uploaded: ArticleAttachment[]) => void,
    setBusy: (b: boolean) => void
  ) => {
    if (!files || files.length === 0) return;
    setBusy(true);
    const uploaded: ArticleAttachment[] = [];
    try {
      for (const file of Array.from(files)) {
        const fd = new FormData();
        fd.append("area", currentArea);
        fd.append("channel", currentChannel);
        fd.append("file", file);
        const res = await apiUpload<ArticleUploadImageResponse>("/admin/api/articles/upload-image", fd);
        if (res.attachment) {
          uploaded.push({
            ...res.attachment,
            previewUrl: trackObjectUrl(URL.createObjectURL(file)),
          });
        }
      }
      if (uploaded.length > 0) {
        onDone(uploaded);
        toast(`已上传 ${uploaded.length} 张图片`, "success");
      }
    } catch (e: unknown) {
      toast(errorMessage(e, "图片上传失败"), "error");
    } finally {
      setBusy(false);
    }
  };

  const submitEditor = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editor || submittingEditor) return;
    if (uploadingEditorImg) {
      toast("图片正在上传，请稍候", "warning");
      return;
    }
    if (!editor.title.trim()) {
      toast("帖子标题不能为空", "warning");
      return;
    }
    const editedId = editor.articleId;
    const area = currentArea;
    const channel = currentChannel;
    const targetSec = sectionId;
    const targetEditorSeq = editorSeqRef.current;
    const targetDetailSeq = editedId && activeDetailIdRef.current === editedId ? detailSeqRef.current : -1;
    setSubmittingEditor(true);
    const cleanAttachments = editor.attachments.map(({ previewUrl: _preview, ...rest }) => rest);
    const payload = {
      area,
      channel,
      title: editor.title.trim(),
      content: editor.content,
      sectionId: Number(editor.sectionId) || 0,
      showCover: editor.showCover,
      coverIndex: cleanAttachments.length > 0 ? Math.min(editor.coverIndex, cleanAttachments.length - 1) : 0,
      attachments: cleanAttachments,
    };
    try {
      if (editor.mode === "create") {
        await apiReq("/admin/api/articles", { method: "POST", body: JSON.stringify(payload) });
        toast("帖子已发布", "success");
      } else if (editedId) {
        await apiReq(`/admin/api/articles/${encodeURIComponent(editedId)}`, {
          method: "PUT",
          body: JSON.stringify(payload),
        });
        toast("帖子已更新", "success");
      }
      if (targetEditorSeq === editorSeqRef.current) {
        setEditor(null);
      }
      const scope = viewScopeRef.current;
      if (scope.area === area && scope.channel === channel && scope.sectionId === targetSec) {
        await loadArticles(area, channel, targetSec);
      }
      if (editedId && targetDetailSeq !== -1 && targetDetailSeq === detailSeqRef.current) {
        const refreshed = await apiReq<ArticleDetailResponse>(
          `/admin/api/articles/${encodeURIComponent(editedId)}?area=${encodeURIComponent(area)}&channel=${encodeURIComponent(channel)}`
        );
        if (targetDetailSeq === detailSeqRef.current && refreshed.article) {
          setDetailArticle(refreshed.article);
        }
      }
    } catch (err: unknown) {
      toast(errorMessage(err, "保存帖子失败"), "error");
    } finally {
      if (targetEditorSeq === editorSeqRef.current) {
        setSubmittingEditor(false);
      }
    }
  };

  const submitComment = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!detailArticle || submittingComment) return;
    if (uploadingCommentImg) {
      toast("图片正在上传，请稍候", "warning");
      return;
    }
    if (!commentText.trim() && commentImages.length === 0) {
      toast("请输入评论内容或上传图片", "warning");
      return;
    }
    const articleId = detailArticle.articleId;
    const area = currentArea;
    const channel = currentChannel;
    const targetDetailSeq = detailSeqRef.current;
    setSubmittingComment(true);
    try {
      await apiReq(`/admin/api/articles/${encodeURIComponent(articleId)}/comments`, {
        method: "POST",
        body: JSON.stringify({
          area,
          channel,
          content: commentText.trim(),
          parentId: replyTarget ? (replyTarget.parentId || replyTarget.commentId) : "",
          replyId: replyTarget ? replyTarget.commentId : "",
          imageList: commentImages.map((img) => img.resource),
        }),
      });
      toast("评论已发表", "success");
      setArticles((prev) =>
        prev.map((a) =>
          a.articleId === articleId ? { ...a, commentCount: (a.commentCount || 0) + 1 } : a
        )
      );
      if (targetDetailSeq === detailSeqRef.current) {
        setCommentText("");
        setCommentImages([]);
        setReplyTarget(null);
        setDetailArticle((prev) =>
          prev && prev.articleId === articleId ? { ...prev, commentCount: (prev.commentCount || 0) + 1 } : prev
        );
        await loadComments(area, channel, articleId, { detailSeq: targetDetailSeq });
      }
    } catch (err: unknown) {
      toast(errorMessage(err, "发表评论失败"), "error");
    } finally {
      if (targetDetailSeq === detailSeqRef.current) {
        setSubmittingComment(false);
      }
    }
  };

  const canDeleteComment = useCallback(
    (comment: CommentRecord | null | undefined): boolean => {
      if (!comment) return false;
      if (typeof comment.canDelete === "boolean") return comment.canDelete;
      return Boolean(selfUid && comment.uid && comment.uid === selfUid);
    },
    [selfUid]
  );

  const loadMoreReplies = async (parent: CommentRecord) => {
    if (!detailArticle || loadingRepliesFor[parent.commentId]) return;
    const targetDetailSeq = detailSeqRef.current;
    const cursor = Number(parent.subCursor || 0);
    setLoadingRepliesFor((prev) => ({ ...prev, [parent.commentId]: true }));
    try {
      const params = new URLSearchParams({
        area: currentArea,
        channel: currentChannel,
        cursor: String(cursor),
        page_size: "50",
      });
      const res = await apiReq<ArticleRepliesResponse>(
        `/admin/api/articles/${encodeURIComponent(detailArticle.articleId)}/comments/${encodeURIComponent(parent.commentId)}/replies?${params.toString()}`
      );
      if (targetDetailSeq !== detailSeqRef.current) return;
      const fetched = Array.isArray(res.items) ? res.items : [];
      const nextCursor = Number(res.nextCursor || 0);
      const hasMore =
        typeof res.hasMore === "boolean"
          ? res.hasMore
          : nextCursor > 0 && nextCursor !== cursor && fetched.length > 0;
      setComments((prev) =>
        prev.map((c) => {
          if (c.commentId !== parent.commentId) return c;
          const mergedMap = new Map<string, CommentRecord>();
          for (const existing of c.subComments || []) mergedMap.set(existing.commentId, existing);
          for (const item of fetched) mergedMap.set(item.commentId, item);
          const merged = Array.from(mergedMap.values()).sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
          return {
            ...c,
            childCount: Math.max(c.childCount || 0, Number(res.childCount || merged.length)),
            subComments: merged,
            subCursor: nextCursor,
            subHasMore: hasMore,
          };
        })
      );
    } catch (err: unknown) {
      if (targetDetailSeq !== detailSeqRef.current) return;
      toast(errorMessage(err, "加载回复列表失败"), "error");
    } finally {
      if (targetDetailSeq === detailSeqRef.current) {
        setLoadingRepliesFor((prev) => ({ ...prev, [parent.commentId]: false }));
      }
    }
  };

  const deleteComment = async (comment: CommentRecord) => {
    if (!detailArticle) return;
    if (!canDeleteComment(comment)) {
      toast("仅支持删除 Bot 自己发表的评论", "warning");
      return;
    }
    const articleId = detailArticle.articleId;
    const area = currentArea;
    const channel = currentChannel;
    const targetDetailSeq = detailSeqRef.current;
    const ok = await confirm("删除评论", "确认删除该条评论？", { okText: "确认删除", danger: true });
    if (!ok) return;
    try {
      await apiReq(
        `/admin/api/articles/${encodeURIComponent(articleId)}/comments/${encodeURIComponent(comment.commentId)}`,
        {
          method: "DELETE",
          body: JSON.stringify({ area, channel }),
        }
      );
      toast("评论已删除", "warning");
      setArticles((prev) =>
        prev.map((a) =>
          a.articleId === articleId
            ? { ...a, commentCount: Math.max(0, (a.commentCount || 0) - 1) }
            : a
        )
      );
      if (targetDetailSeq === detailSeqRef.current) {
        const isSub = Boolean(comment.parentId);
        setComments((prev) =>
          isSub
            ? prev.map((parent) =>
                parent.commentId === comment.parentId
                  ? {
                      ...parent,
                      childCount: Math.max(0, (parent.childCount || 0) - 1),
                      subComments: (parent.subComments || []).filter((s) => s.commentId !== comment.commentId),
                    }
                  : parent
              )
            : prev.filter((c) => c.commentId !== comment.commentId)
        );
        setCommentCount((c) => Math.max(0, c - 1));
        setDetailArticle((prev) =>
          prev && prev.articleId === articleId
            ? { ...prev, commentCount: Math.max(0, (prev.commentCount || 0) - 1) }
            : prev
        );
      }
    } catch (err: unknown) {
      toast(errorMessage(err, "删除评论失败"), "error");
    }
  };

  const toggleLikeComment = async (comment: CommentRecord) => {
    if (!detailArticle) return;
    const articleId = detailArticle.articleId;
    const targetDetailSeq = detailSeqRef.current;
    const nextLiked = !comment.liked;
    try {
      await apiReq(
        `/admin/api/articles/${encodeURIComponent(articleId)}/comments/${encodeURIComponent(comment.commentId)}/like`,
        {
          method: "POST",
          body: JSON.stringify({ area: currentArea, channel: currentChannel, liked: nextLiked }),
        }
      );
      if (targetDetailSeq !== detailSeqRef.current) return;
      const patchOne = (c: CommentRecord): CommentRecord =>
        c.commentId === comment.commentId
          ? { ...c, liked: nextLiked, likeCount: Math.max(0, (c.likeCount || 0) + (nextLiked ? 1 : -1)) }
          : {
              ...c,
              subComments: (c.subComments || []).map((s) =>
                s.commentId === comment.commentId
                  ? { ...s, liked: nextLiked, likeCount: Math.max(0, (s.likeCount || 0) + (nextLiked ? 1 : -1)) }
                  : s
              ),
            };
      setComments((prev) => prev.map(patchOne));
    } catch (err: unknown) {
      toast(errorMessage(err, "评论点赞失败"), "error");
    }
  };

  const createSection = async (e: React.FormEvent) => {
    e.preventDefault();
    const name = newSectionName.trim();
    if (!name) {
      toast("分区名称不能为空", "warning");
      return;
    }
    try {
      await apiReq("/admin/api/articles/sections", {
        method: "POST",
        body: JSON.stringify({ area: currentArea, channel: currentChannel, name }),
      });
      setNewSectionName("");
      toast("分区已创建", "success");
      await loadSections(currentArea, currentChannel);
    } catch (err: unknown) {
      toast(errorMessage(err, "创建分区失败"), "error");
    }
  };

  const saveSectionName = async (sec: ArticleSection) => {
    const name = (sectionDrafts[sec.id] || "").trim();
    if (!name) {
      toast("分区名称不能为空", "warning");
      return;
    }
    try {
      await apiReq(`/admin/api/articles/sections/${sec.id}`, {
        method: "PUT",
        body: JSON.stringify({ area: currentArea, channel: currentChannel, name }),
      });
      toast("分区名称已更新", "success");
      await loadSections(currentArea, currentChannel);
    } catch (err: unknown) {
      toast(errorMessage(err, "更新分区失败"), "error");
    }
  };

  const deleteSection = async (sec: ArticleSection) => {
    const ok = await confirm("删除分区", `确认删除分区「${sec.name}」？`, { okText: "确认删除", danger: true });
    if (!ok) return;
    try {
      await apiReq(`/admin/api/articles/sections/${sec.id}`, {
        method: "DELETE",
        body: JSON.stringify({ area: currentArea, channel: currentChannel }),
      });
      toast("分区已删除", "warning");
      if (sectionId === sec.id) {
        viewScopeRef.current = { area: currentArea, channel: currentChannel, sectionId: 0 };
        setSectionId(0);
        await loadArticles(currentArea, currentChannel, 0);
      }
      await loadSections(currentArea, currentChannel);
    } catch (err: unknown) {
      toast(errorMessage(err, "删除分区失败"), "error");
    }
  };

  const filteredArticles = useMemo(() => {
    const q = keyword.trim().toLowerCase();
    if (!q) return articles;
    return articles.filter((a) => {
      const hay = `${a.title} ${a.summary} ${a.content} ${a.authorName || ""} ${a.articleId}`.toLowerCase();
      return hay.includes(q);
    });
  }, [articles, keyword]);

  const sectionOptions = useMemo(
    () => [
      { value: "0", label: "不指定分区" },
      ...sections.map((s) => ({ value: String(s.id), label: s.name })),
    ],
    [sections]
  );

  return (
    <div className="ed-chapter">
      <div className="ed-chapter-bar">
        <div className="ed-chapter-bar__left">
          <h2 className="ed-chapter-bar__title">帖子管理</h2>
        </div>
        <div className="ed-chapter-bar__actions">
          <EdButton
            size="sm"
            variant="ghost"
            onClick={() => loadArticles(currentArea, currentChannel, sectionId)}
            disabled={!currentChannel}
          >
            <RefreshCw size={13} style={{ marginInlineEnd: 5 }} />
            刷新
          </EdButton>
          <EdButton
            size="sm"
            variant="ghost"
            onClick={() => setSectionSheetOpen(true)}
            disabled={!currentChannel}
          >
            <SlidersHorizontal size={13} style={{ marginInlineEnd: 5 }} />
            分区管理
          </EdButton>
          <EdButton size="sm" variant="primary" onClick={openCreateEditor} disabled={!currentChannel}>
            <Plus size={14} style={{ marginInlineEnd: 4 }} />
            发布帖子
          </EdButton>
        </div>
      </div>

      <AreaStrip
        areas={areas}
        value={currentArea}
        onChange={(id) => {
          viewScopeRef.current = { area: id, channel: "", sectionId: 0 };
          setCurrentArea(id);
          void loadChannelsForArea(id);
        }}
        onReorder={(next) => {
          setAreas(next);
          saveAreaOrder(next.map((a) => a.id));
        }}
      />

      <section className="ed-cell ed-article-toolbar">
        {loadingChannels ? (
          <div style={{ fontSize: 13, color: "var(--ink-faint)" }}>正在加载帖子频道...</div>
        ) : channels.length === 0 ? (
          <div className="ed-empty" style={{ padding: "26px 12px" }}>
            <div style={{ marginBottom: 12 }}>当前域还没有帖子频道</div>
            <EdButton size="sm" variant="primary" onClick={() => navigate("areas")}>
              前往域管理创建帖子频道
            </EdButton>
          </div>
        ) : (
          <>
            <div className="ed-article-tablist" role="tablist" aria-label="帖子频道">
              {channels.map((ch) => {
                const active = ch.id === currentChannel;
                return (
                  <button
                    key={ch.id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className="ed-article-tab"
                    onClick={(e) => handleSelectChannel(ch.id, e.currentTarget)}
                  >
                    <span>{ch.name}</span>
                    {ch.secret && <span className="ed-tag ed-tag--err">私密</span>}
                  </button>
                );
              })}
            </div>

            <div className="ed-article-filters">
              <div className="ed-article-pills" role="group" aria-label="帖子分区筛选">
                <button
                  type="button"
                  className="ed-article-pill"
                  aria-pressed={sectionId === 0}
                  onClick={() => handleSelectSection(0)}
                >
                  全部
                </button>
                <button
                  type="button"
                  className="ed-article-pill"
                  aria-pressed={sectionId === -1}
                  onClick={() => handleSelectSection(-1)}
                >
                  Bot 发布
                </button>
                {sections.map((sec) => (
                  <button
                    key={sec.id}
                    type="button"
                    className="ed-article-pill"
                    aria-pressed={sectionId === sec.id}
                    onClick={() => handleSelectSection(sec.id)}
                  >
                    {sec.name}
                  </button>
                ))}
              </div>

              <search className="ed-article-search">
                <label htmlFor={searchId} className="ed-visually-hidden">
                  筛选已加载帖子
                </label>
                <Search size={14} style={{ color: "var(--ink-faint)", flexShrink: 0 }} aria-hidden="true" />
                <input
                  id={searchId}
                  type="search"
                  className="ed-input"
                  value={keyword}
                  placeholder="筛选标题、正文或作者..."
                  onChange={(e) => setKeyword(e.target.value)}
                />
              </search>
            </div>
          </>
        )}
      </section>

      {currentChannel && (
        <section>
          <ArticleCardGrid
            articles={filteredArticles}
            loadingList={loadingList}
            loadingMore={loadingMore}
            hasMore={hasMore}
            keyword={keyword}
            sectionNameMap={sectionNameMap}
            canEditArticle={canEditArticle}
            onOpenDetail={openDetail}
            onEditArticle={openEditEditor}
            onToggleLike={toggleLikeArticle}
            onDeleteArticle={deleteArticle}
            onLoadMore={() =>
              void loadArticles(currentArea, currentChannel, sectionId, {
                append: true,
                cursor: nextCursor,
                cursorState: nextCursorState,
              })
            }
          />
        </section>
      )}

      <ArticleDetailSheet
        article={detailArticle}
        detailLoading={detailLoading}
        sectionNameMap={sectionNameMap}
        canEditArticle={canEditArticle}
        canDeleteComment={canDeleteComment}
        comments={comments}
        commentCount={commentCount}
        commentHasMore={commentHasMore}
        commentsLoading={commentsLoading}
        commentText={commentText}
        setCommentText={setCommentText}
        commentImages={commentImages}
        setCommentImages={setCommentImages}
        replyTarget={replyTarget}
        setReplyTarget={setReplyTarget}
        uploadingCommentImg={uploadingCommentImg}
        submittingComment={submittingComment}
        loadingRepliesFor={loadingRepliesFor}
        onClose={closeDetail}
        onToggleLikeArticle={toggleLikeArticle}
        onEditArticle={openEditEditor}
        onDeleteArticle={deleteArticle}
        onRefreshComments={() =>
          detailArticle && void loadComments(currentArea, currentChannel, detailArticle.articleId)
        }
        onLoadMoreComments={() =>
          detailArticle &&
          void loadComments(currentArea, currentChannel, detailArticle.articleId, {
            append: true,
            cursor: commentNextCursor,
          })
        }
        onSubmitComment={submitComment}
        onUploadCommentImages={(files) => {
          const targetDetailSeq = detailSeqRef.current;
          void uploadImages(
            files,
            (items) => {
              if (targetDetailSeq !== detailSeqRef.current) return;
              setCommentImages((prev) => [...prev, ...items]);
            },
            (busy) => {
              if (targetDetailSeq === detailSeqRef.current) setUploadingCommentImg(busy);
            }
          );
        }}
        onToggleLikeComment={toggleLikeComment}
        onDeleteComment={deleteComment}
        onLoadMoreReplies={loadMoreReplies}
      />

      <ArticleEditorSheet
        editor={editor}
        setEditor={setEditor}
        sectionOptions={sectionOptions}
        uploadingEditorImg={uploadingEditorImg}
        submittingEditor={submittingEditor}
        onClose={closeEditor}
        onSubmit={submitEditor}
        onUploadImages={(files) => {
          const targetEditorSeq = editorSeqRef.current;
          void uploadImages(
            files,
            (items) => {
              if (targetEditorSeq !== editorSeqRef.current) return;
              setEditor((prev) => (prev ? { ...prev, attachments: [...prev.attachments, ...items] } : prev));
            },
            (busy) => {
              if (targetEditorSeq === editorSeqRef.current) setUploadingEditorImg(busy);
            }
          );
        }}
      />

      <SectionManagerSheet
        open={sectionSheetOpen}
        sections={sections}
        sectionDrafts={sectionDrafts}
        setSectionDrafts={setSectionDrafts}
        newSectionName={newSectionName}
        setNewSectionName={setNewSectionName}
        onClose={() => setSectionSheetOpen(false)}
        onCreateSection={createSection}
        onSaveSection={saveSectionName}
        onDeleteSection={deleteSection}
      />
    </div>
  );
}

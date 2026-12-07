import React, { useId } from "react";
import { Heart, ImagePlus, Pencil, Send, Trash2, X } from "lucide-react";
import { EdButton, SlideSheet } from "../../components/EditorialPrimitives";
import type { ArticleAttachment, ArticleRecord, CommentRecord } from "../../lib/types";
import { formatTime, isVideoAttachment, parseArticleDetailMedia, resolveMediaSrc, stateLabel } from "./media";

function CommentItemView({
  comment,
  isSub,
  canDelete,
  onLike,
  onReply,
  onDelete,
}: {
  comment: CommentRecord;
  isSub?: boolean;
  canDelete: boolean;
  onLike: () => void;
  onReply: () => void;
  onDelete: () => void;
}) {
  return (
    <>
      <div className="ed-article-comment__head">
        <div className="ed-article-author">
          {comment.authorAvatar && (
            <img src={comment.authorAvatar} alt="" className="ed-article-author__avatar" loading="lazy" />
          )}
          <span className="ed-article-author__name">{comment.authorName || comment.uid.slice(0, 8)}</span>
          {comment.isOwn && <span className="ed-tag ed-tag--ok">Bot</span>}
          {comment.isArticleAuthor && <span className="ed-tag ed-tag--gold">作者</span>}
          {comment.replyToName && (
            <span style={{ fontSize: 12, color: "var(--ink-faint)" }}>回复 @{comment.replyToName}</span>
          )}
        </div>
        <span style={{ fontSize: 11.5, color: "var(--ink-faint)" }}>{formatTime(comment.createdAt)}</span>
      </div>

      {comment.content && <p className="ed-article-comment__text">{comment.content}</p>}

      {comment.imageList && comment.imageList.length > 0 && (
        <div
          className="ed-article-media-grid"
          style={{ gridTemplateColumns: `repeat(auto-fill, minmax(${isSub ? 90 : 100}px, 1fr))` }}
        >
          {comment.imageList.map((img, idx) =>
            img.url ? (
              <a
                key={`${img.url}-${idx}`}
                href={img.url}
                target="_blank"
                rel="noopener noreferrer"
                className="ed-article-media-item"
              >
                <img src={img.url} alt={`${isSub ? "回复" : "评论"}配图 ${idx + 1}`} loading="lazy" />
              </a>
            ) : null
          )}
        </div>
      )}

      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
        <div style={{ display: "flex", gap: 6 }}>
          <EdButton size="sm" variant={comment.liked ? "primary" : "ghost"} onClick={onLike}>
            <Heart size={11} fill={comment.liked ? "currentColor" : "none"} style={{ marginInlineEnd: 4 }} />
            {comment.likeCount}
          </EdButton>
          <EdButton size="sm" variant="ghost" onClick={onReply}>
            回复
          </EdButton>
        </div>
        {canDelete && (
          <EdButton size="sm" variant="danger" onClick={onDelete}>
            删除
          </EdButton>
        )}
      </div>
    </>
  );
}

export function ArticleDetailSheet({
  article,
  detailLoading,
  sectionNameMap,
  canEditArticle,
  canDeleteComment,
  comments,
  commentCount,
  commentHasMore,
  commentsLoading,
  commentText,
  setCommentText,
  commentImages,
  setCommentImages,
  replyTarget,
  setReplyTarget,
  uploadingCommentImg,
  submittingComment,
  loadingRepliesFor,
  onClose,
  onToggleLikeArticle,
  onEditArticle,
  onDeleteArticle,
  onRefreshComments,
  onLoadMoreComments,
  onSubmitComment,
  onUploadCommentImages,
  onToggleLikeComment,
  onDeleteComment,
  onLoadMoreReplies,
}: {
  article: ArticleRecord | null;
  detailLoading: boolean;
  sectionNameMap: Map<number, string>;
  canEditArticle: (item: ArticleRecord) => boolean;
  canDeleteComment: (comment: CommentRecord) => boolean;
  comments: CommentRecord[];
  commentCount: number;
  commentHasMore: boolean;
  commentsLoading: boolean;
  commentText: string;
  setCommentText: (v: string) => void;
  commentImages: ArticleAttachment[];
  setCommentImages: React.Dispatch<React.SetStateAction<ArticleAttachment[]>>;
  replyTarget: CommentRecord | null;
  setReplyTarget: (c: CommentRecord | null) => void;
  uploadingCommentImg: boolean;
  submittingComment: boolean;
  loadingRepliesFor: Record<string, boolean>;
  onClose: () => void;
  onToggleLikeArticle: (item: ArticleRecord) => void;
  onEditArticle: (item: ArticleRecord) => void;
  onDeleteArticle: (item: ArticleRecord) => void;
  onRefreshComments: () => void;
  onLoadMoreComments: () => void;
  onSubmitComment: (e: React.FormEvent) => void;
  onUploadCommentImages: (files: FileList | null) => void;
  onToggleLikeComment: (c: CommentRecord) => void;
  onDeleteComment: (c: CommentRecord) => void;
  onLoadMoreReplies: (parent: CommentRecord) => void;
}) {
  const commentInputId = useId();
  const detailBadge = article ? stateLabel(article.state) : null;

  return (
    <SlideSheet
      open={!!article}
      wide
      title={article?.title || "帖子详情"}
      onClose={onClose}
      footer={
        article && (
          <>
            <EdButton variant={article.liked ? "primary" : "ghost"} onClick={() => onToggleLikeArticle(article)}>
              <Heart size={13} fill={article.liked ? "currentColor" : "none"} style={{ marginInlineEnd: 5 }} />
              {article.liked ? `已赞 (${article.likeCount})` : `点赞 (${article.likeCount})`}
            </EdButton>
            {canEditArticle(article) && (
              <EdButton variant="ghost" onClick={() => onEditArticle(article)}>
                <Pencil size={13} style={{ marginInlineEnd: 5 }} />
                编辑帖子
              </EdButton>
            )}
            <EdButton variant="danger" onClick={() => onDeleteArticle(article)}>
              <Trash2 size={13} style={{ marginInlineEnd: 5 }} />
              删除帖子
            </EdButton>
          </>
        )
      }
    >
      {article && (
        <div style={{ display: "grid", gap: 18 }}>
          <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
            <div className="ed-article-author">
              {article.authorAvatar && (
                <img src={article.authorAvatar} alt="" className="ed-article-author__avatar" />
              )}
              <span className="ed-article-author__name">{article.authorName || article.authorUid}</span>
              <span style={{ fontSize: 12, color: "var(--ink-faint)" }}>
                {formatTime(article.publishTime || article.createdAt)}
              </span>
              {article.ipAddress && (
                <span style={{ fontSize: 11.5, color: "var(--ink-faint)" }}>· {article.ipAddress}</span>
              )}
            </div>
            <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
              {article.isTop && <span className="ed-tag ed-tag--gold">置顶</span>}
              {article.sectionId > 0 && sectionNameMap.get(article.sectionId) && (
                <span className="ed-tag">{sectionNameMap.get(article.sectionId)}</span>
              )}
              {detailBadge && <span className={`ed-tag ${detailBadge.cls}`}>{detailBadge.text}</span>}
              <span className="ed-tag ed-tag--muted">浏览 {article.watchCount}</span>
            </div>
          </div>

          {detailLoading ? (
            <div style={{ fontSize: 13, color: "var(--ink-faint)" }}>正在拉取完整内容...</div>
          ) : (() => {
            const { blocks, remainingAttachments } = parseArticleDetailMedia(article);
            return (
              <>
                <div className="ed-article-detail__content">
                  {blocks.length === 0 ? (
                    <div className="ed-article-detail__text">（无正文内容）</div>
                  ) : (
                    blocks.map((block, idx) => {
                      if (block.kind === "text") {
                        return (
                          <div key={`txt-${idx}`} className="ed-article-detail__text">
                            {block.text}
                          </div>
                        );
                      }
                      if (block.kind === "video") {
                        return (
                          <div key={`vid-${idx}`} className="ed-article-inline-media">
                            <video controls playsInline preload="metadata" poster={block.poster} src={block.src} />
                          </div>
                        );
                      }
                      return (
                        <a
                          key={`img-${idx}`}
                          href={block.src}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="ed-article-inline-media"
                          title="点击新窗口查看原图"
                        >
                          <img src={block.src} alt={block.alt} loading="lazy" />
                        </a>
                      );
                    })
                  )}
                </div>

                {remainingAttachments.length > 0 && (
                  <div className="ed-article-media-grid">
                    {remainingAttachments.map((att, idx) => {
                      const src = resolveMediaSrc(att);
                      if (!src) return null;
                      if (isVideoAttachment(att)) {
                        return (
                          <div key={`${att.resource}-${idx}`} className="ed-article-media-item">
                            <video
                              controls
                              playsInline
                              preload="metadata"
                              poster={att.cover && /^https?:\/\//i.test(att.cover) ? att.cover : undefined}
                              src={src}
                            />
                          </div>
                        );
                      }
                      return (
                        <a
                          key={`${att.resource}-${idx}`}
                          href={src}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="ed-article-media-item"
                          title="点击新窗口查看原图"
                        >
                          <img src={src} alt={`附件 ${idx + 1}`} loading="lazy" />
                        </a>
                      );
                    })}
                  </div>
                )}
              </>
            );
          })()}

          <div style={{ display: "grid", gap: 12, paddingTop: 6, borderTop: "1px solid var(--rule)" }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
              <div className="ed-label">
                <span>COMMENTS</span>
                <span className="ed-label__zh">评论 ({commentCount})</span>
              </div>
              <EdButton size="sm" variant="ghost" onClick={onRefreshComments}>
                刷新评论
              </EdButton>
            </div>

            <form onSubmit={onSubmitComment} style={{ display: "grid", gap: 10 }}>
              {replyTarget && (
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    fontSize: 12.5,
                    color: "var(--accent-hover)",
                    padding: "6px 10px",
                    borderRadius: 10,
                    background: "var(--accent-soft)",
                  }}
                >
                  <span>回复 @{replyTarget.authorName || replyTarget.uid.slice(0, 8)}</span>
                  <button
                    type="button"
                    className="ed-sheet__close"
                    style={{ width: 22, height: 22 }}
                    onClick={() => setReplyTarget(null)}
                    aria-label="取消回复"
                  >
                    <X size={12} />
                  </button>
                </div>
              )}
              <label htmlFor={commentInputId} className="ed-visually-hidden">
                评论内容
              </label>
              <textarea
                id={commentInputId}
                className="ed-input"
                rows={2}
                style={{ resize: "vertical" }}
                value={commentText}
                placeholder={replyTarget ? `回复 ${replyTarget.authorName || ""}...` : "发表评论（Ctrl+Enter 快速提交）..."}
                onChange={(e) => setCommentText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.nativeEvent.isComposing) return;
                  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
                    e.preventDefault();
                    onSubmitComment(e as unknown as React.FormEvent);
                  }
                }}
              />
              {commentImages.length > 0 && (
                <div className="ed-article-media-grid" style={{ gridTemplateColumns: "repeat(auto-fill, minmax(92px, 1fr))" }}>
                  {commentImages.map((img, idx) => (
                    <div key={`${img.resource}-${idx}`} className="ed-article-media-item">
                      {img.previewUrl && <img src={img.previewUrl} alt={`评论图片 ${idx + 1}`} />}
                      <div className="ed-article-media-item__bar">
                        <span style={{ fontSize: 10, color: "#fff" }}>图 {idx + 1}</span>
                        <button
                          type="button"
                          className="ed-sheet__close"
                          style={{ width: 20, height: 20 }}
                          onClick={() => setCommentImages((prev) => prev.filter((_, i) => i !== idx))}
                          aria-label="移除图片"
                        >
                          <X size={11} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <label className="ed-article-upload-label">
                  <input
                    type="file"
                    accept="image/*"
                    multiple
                    className="ed-visually-hidden"
                    disabled={uploadingCommentImg}
                    onChange={(e) => {
                      onUploadCommentImages(e.currentTarget.files);
                      e.currentTarget.value = "";
                    }}
                  />
                  <ImagePlus size={14} aria-hidden="true" />
                  <span>{uploadingCommentImg ? "上传中..." : "添加图片"}</span>
                </label>
                <EdButton type="submit" size="sm" variant="primary" disabled={submittingComment || uploadingCommentImg}>
                  <Send size={12} style={{ marginInlineEnd: 5 }} />
                  {submittingComment ? "发送中..." : uploadingCommentImg ? "图片上传中..." : replyTarget ? "发送回复" : "发表评论"}
                </EdButton>
              </div>
            </form>

            <div className="ed-article-comments">
              {commentsLoading && comments.length === 0 ? (
                <div style={{ fontSize: 13, color: "var(--ink-faint)", padding: "12px 0" }}>正在加载评论...</div>
              ) : comments.length === 0 ? (
                <div className="ed-empty" style={{ padding: "18px 0" }}>暂无评论</div>
              ) : (
                comments.map((c) => {
                  const subs = Array.isArray(c.subComments) ? c.subComments : [];
                  const remainingSubs = Math.max(0, (c.childCount || 0) - subs.length);
                  const hasMoreSubs = typeof c.subHasMore === "boolean" ? c.subHasMore : remainingSubs > 0;
                  return (
                    <div key={c.commentId} className="ed-article-comment">
                      <CommentItemView
                        comment={c}
                        canDelete={canDeleteComment(c)}
                        onLike={() => onToggleLikeComment(c)}
                        onReply={() => setReplyTarget(c)}
                        onDelete={() => onDeleteComment(c)}
                      />

                      {(subs.length > 0 || hasMoreSubs) && (
                        <div className="ed-article-subcomments">
                          {subs.map((sub) => (
                            <div key={sub.commentId} className="ed-article-subcomment">
                              <CommentItemView
                                comment={sub}
                                isSub
                                canDelete={canDeleteComment(sub)}
                                onLike={() => onToggleLikeComment(sub)}
                                onReply={() => setReplyTarget({ ...sub, parentId: sub.parentId || c.commentId })}
                                onDelete={() => onDeleteComment(sub)}
                              />
                            </div>
                          ))}

                          {hasMoreSubs && (
                            <div>
                              <EdButton
                                size="sm"
                                variant="ghost"
                                disabled={!!loadingRepliesFor[c.commentId]}
                                onClick={() => onLoadMoreReplies(c)}
                              >
                                {loadingRepliesFor[c.commentId]
                                  ? "加载中..."
                                  : remainingSubs > 0
                                    ? `展开其余 ${remainingSubs} 条回复`
                                    : "加载更多回复"}
                              </EdButton>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })
              )}

              {commentHasMore && (
                <div style={{ display: "flex", justifyContent: "center", paddingTop: 4 }}>
                  <EdButton size="sm" variant="ghost" disabled={commentsLoading} onClick={onLoadMoreComments}>
                    加载更多评论
                  </EdButton>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </SlideSheet>
  );
}

import React from "react";
import { Eye, Heart, MessageSquare, Pencil, Trash2 } from "lucide-react";
import { EdButton } from "../../components/EditorialPrimitives";
import type { ArticleRecord } from "../../lib/types";
import { cleanArticlePreview, formatTime, resolveCardCover, stateLabel } from "./media";

export function ArticleCardGrid({
  articles,
  loadingList,
  loadingMore,
  hasMore,
  keyword,
  sectionNameMap,
  canEditArticle,
  onOpenDetail,
  onEditArticle,
  onToggleLike,
  onDeleteArticle,
  onLoadMore,
}: {
  articles: ArticleRecord[];
  loadingList: boolean;
  loadingMore: boolean;
  hasMore: boolean;
  keyword: string;
  sectionNameMap: Map<number, string>;
  canEditArticle: (item: ArticleRecord) => boolean;
  onOpenDetail: (item: ArticleRecord) => void;
  onEditArticle: (item: ArticleRecord) => void;
  onToggleLike: (item: ArticleRecord) => void;
  onDeleteArticle: (item: ArticleRecord) => void;
  onLoadMore: () => void;
}) {
  if (loadingList) {
    return (
      <div className="ed-article-grid" aria-busy="true">
        {[1, 2, 3, 4, 5, 6].map((idx) => (
          <div key={idx} className="ed-article-skeleton" />
        ))}
      </div>
    );
  }

  if (articles.length === 0) {
    return (
      <div className="ed-cell ed-empty" style={{ padding: "48px 18px" }}>
        {keyword.trim() ? "没有匹配的帖子" : "该分区暂无帖子"}
      </div>
    );
  }

  return (
    <>
      <div className="ed-article-grid">
        {articles.map((item) => {
          const coverSrc = resolveCardCover(item);
          const previewText = cleanArticlePreview(item.summary || item.content);
          const badge = stateLabel(item.state);
          const secName = item.sectionId ? sectionNameMap.get(item.sectionId) : "";
          const canEdit = canEditArticle(item);
          const isOwnPost = Boolean(item.isOwn || canEdit);
          return (
            <article key={item.articleId} className="ed-article-card">
              {coverSrc && (
                <div className="ed-article-card__cover" onClick={() => onOpenDetail(item)}>
                  <img src={coverSrc} alt={item.title || "帖子封面"} loading="lazy" />
                </div>
              )}
              <div className="ed-article-card__body">
                {(item.isTop || isOwnPost || secName || badge) && (
                  <div className="ed-article-card__badges">
                    {item.isTop && <span className="ed-tag ed-tag--gold">置顶</span>}
                    {isOwnPost && <span className="ed-tag ed-tag--ok">Bot</span>}
                    {secName && <span className="ed-tag">{secName}</span>}
                    {badge && <span className={`ed-tag ${badge.cls}`}>{badge.text}</span>}
                  </div>
                )}
                <h3 className="ed-article-card__title" onClick={() => onOpenDetail(item)}>
                  {item.title || "(无标题)"}
                </h3>
                {previewText && <p className="ed-article-card__summary">{previewText}</p>}
                <div className="ed-article-card__meta">
                  <div className="ed-article-author">
                    {item.authorAvatar && (
                      <img src={item.authorAvatar} alt="" className="ed-article-author__avatar" loading="lazy" />
                    )}
                    <span className="ed-article-author__name">{item.authorName || item.authorUid.slice(0, 8)}</span>
                    <span>{formatTime(item.publishTime || item.createdAt)}</span>
                  </div>
                  <div className="ed-article-stats">
                    <span className="ed-article-stat" title="点赞">
                      <Heart size={12} fill={item.liked ? "currentColor" : "none"} />
                      {item.likeCount}
                    </span>
                    <span className="ed-article-stat" title="评论">
                      <MessageSquare size={12} />
                      {item.commentCount}
                    </span>
                    <span className="ed-article-stat" title="浏览">
                      <Eye size={12} />
                      {item.watchCount}
                    </span>
                  </div>
                </div>
              </div>
              <div className="ed-article-card__foot">
                <div style={{ display: "flex", gap: 6 }}>
                  <EdButton size="sm" variant="ghost" onClick={() => onOpenDetail(item)}>
                    查看
                  </EdButton>
                  {canEdit && (
                    <EdButton size="sm" variant="ghost" onClick={() => onEditArticle(item)}>
                      <Pencil size={12} style={{ marginInlineEnd: 4 }} />
                      编辑
                    </EdButton>
                  )}
                  <EdButton
                    size="sm"
                    variant={item.liked ? "primary" : "ghost"}
                    onClick={() => onToggleLike(item)}
                  >
                    <Heart size={12} fill={item.liked ? "currentColor" : "none"} style={{ marginInlineEnd: 4 }} />
                    {item.liked ? "已赞" : "点赞"}
                  </EdButton>
                </div>
                <EdButton size="sm" variant="danger" onClick={() => onDeleteArticle(item)}>
                  <Trash2 size={12} />
                </EdButton>
              </div>
            </article>
          );
        })}
      </div>

      {hasMore && (
        <div style={{ display: "flex", justifyContent: "center", marginTop: 18 }}>
          <EdButton variant="ghost" disabled={loadingMore} onClick={onLoadMore}>
            {loadingMore ? "加载中..." : "加载更多帖子"}
          </EdButton>
        </div>
      )}
    </>
  );
}

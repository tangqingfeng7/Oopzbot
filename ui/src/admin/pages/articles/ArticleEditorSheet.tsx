import React, { useId } from "react";
import { ImagePlus, X } from "lucide-react";
import { EdButton, EditorialSelect, SlideSheet, ToggleSwitch } from "../../components/EditorialPrimitives";
import type { ArticleEditorState, ArticleSection } from "../../lib/types";
import { isVideoAttachment, resolveMediaSrc, resolvePreviewImage } from "./media";

export function ArticleEditorSheet({
  editor,
  setEditor,
  sectionOptions,
  uploadingEditorImg,
  submittingEditor,
  onClose,
  onSubmit,
  onUploadImages,
}: {
  editor: ArticleEditorState | null;
  setEditor: React.Dispatch<React.SetStateAction<ArticleEditorState | null>>;
  sectionOptions: { value: string; label: string }[];
  uploadingEditorImg: boolean;
  submittingEditor: boolean;
  onClose: () => void;
  onSubmit: (e: React.FormEvent) => void;
  onUploadImages: (files: FileList | null) => void;
}) {
  const titleId = useId();
  const contentId = useId();

  return (
    <SlideSheet
      open={!!editor}
      wide
      title={editor?.mode === "edit" ? "编辑帖子" : "发布新帖子"}
      onClose={onClose}
      footer={
        editor && (
          <>
            <EdButton variant="ghost" onClick={onClose}>取消</EdButton>
            <EdButton type="submit" form="article-editor-form" variant="primary" disabled={submittingEditor || uploadingEditorImg}>
              {submittingEditor ? "提交中..." : uploadingEditorImg ? "图片上传中..." : editor.mode === "edit" ? "保存修改" : "立即发布"}
            </EdButton>
          </>
        )
      }
    >
      {editor && (
        <form id="article-editor-form" onSubmit={onSubmit} style={{ display: "grid", gap: 16 }}>
          <div className="ed-field">
            <label htmlFor={titleId} className="ed-field__label">
              帖子标题 <span aria-hidden="true">*</span>
            </label>
            <input
              id={titleId}
              name="title"
              className="ed-input"
              required
              value={editor.title}
              placeholder="输入帖子标题"
              onChange={(e) => setEditor({ ...editor, title: e.target.value })}
            />
          </div>

          <div className="ed-form-grid">
            <div className="ed-field">
              <label className="ed-field__label">所属分区</label>
              <EditorialSelect
                value={editor.sectionId}
                onChange={(v) => setEditor({ ...editor, sectionId: v })}
                options={sectionOptions}
              />
            </div>
            <div className="ed-switch-row" style={{ alignSelf: "end", height: 40 }}>
              <span className="ed-field__label">详情页显示封面</span>
              <ToggleSwitch
                checked={editor.showCover}
                onChange={(v) => setEditor({ ...editor, showCover: v })}
                ariaLabel="详情页显示封面"
              />
            </div>
          </div>

          <div className="ed-field">
            <label htmlFor={contentId} className="ed-field__label">正文内容</label>
            <textarea
              id={contentId}
              name="content"
              className="ed-input ed-article-textarea"
              value={editor.content}
              placeholder="输入帖子正文..."
              onChange={(e) => setEditor({ ...editor, content: e.target.value })}
            />
          </div>

          <div style={{ display: "grid", gap: 10 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
              <span className="ed-field__label">配图附件（{editor.attachments.length}）</span>
              <label className="ed-article-upload-label">
                <input
                  type="file"
                  accept="image/*"
                  multiple
                  className="ed-visually-hidden"
                  disabled={uploadingEditorImg}
                  onChange={(e) => {
                    onUploadImages(e.currentTarget.files);
                    e.currentTarget.value = "";
                  }}
                />
                <ImagePlus size={14} aria-hidden="true" />
                <span>{uploadingEditorImg ? "上传中..." : "上传图片"}</span>
              </label>
            </div>

            {editor.attachments.length > 0 && (
              <div className="ed-article-media-grid">
                {editor.attachments.map((att, idx) => {
                  const video = isVideoAttachment(att);
                  const previewImg = resolvePreviewImage(att);
                  const mediaSrc = resolveMediaSrc(att);
                  const isCover = editor.coverIndex === idx;
                  return (
                    <div key={`${att.resource}-${idx}`} className="ed-article-media-item">
                      {previewImg ? (
                        <img src={previewImg} alt={video ? `视频封面 ${idx + 1}` : `附件 ${idx + 1}`} />
                      ) : video && mediaSrc ? (
                        <video muted playsInline preload="metadata" src={mediaSrc} />
                      ) : (
                        <div className="ed-empty" style={{ padding: 12, fontSize: 11 }}>
                          {video ? "视频附件" : att.resource.split("/").pop()}
                        </div>
                      )}
                      <div className="ed-article-media-item__bar">
                        <div style={{ display: "flex", gap: 4 }}>
                          {video && <span className="ed-tag ed-tag--ok">视频</span>}
                          <button
                            type="button"
                            className={`ed-tag ${isCover ? "ed-tag--gold" : "ed-tag--muted"}`}
                            style={{ border: "none", cursor: "pointer" }}
                            onClick={() => setEditor({ ...editor, coverIndex: idx })}
                          >
                            {isCover ? "封面" : "设为封面"}
                          </button>
                        </div>
                        <button
                          type="button"
                          className="ed-sheet__close"
                          style={{ width: 22, height: 22 }}
                          onClick={() => {
                            const next = editor.attachments.filter((_, i) => i !== idx);
                            const nextCover =
                              idx < editor.coverIndex
                                ? editor.coverIndex - 1
                                : Math.min(editor.coverIndex, Math.max(0, next.length - 1));
                            setEditor({ ...editor, attachments: next, coverIndex: nextCover });
                          }}
                          aria-label="移除附件"
                        >
                          <X size={11} />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </form>
      )}
    </SlideSheet>
  );
}

export function SectionManagerSheet({
  open,
  sections,
  sectionDrafts,
  setSectionDrafts,
  newSectionName,
  setNewSectionName,
  onClose,
  onCreateSection,
  onSaveSection,
  onDeleteSection,
}: {
  open: boolean;
  sections: ArticleSection[];
  sectionDrafts: Record<number, string>;
  setSectionDrafts: React.Dispatch<React.SetStateAction<Record<number, string>>>;
  newSectionName: string;
  setNewSectionName: (v: string) => void;
  onClose: () => void;
  onCreateSection: (e: React.FormEvent) => void;
  onSaveSection: (sec: ArticleSection) => void;
  onDeleteSection: (sec: ArticleSection) => void;
}) {
  const newSectionId = useId();

  return (
    <SlideSheet open={open} title="分区管理" onClose={onClose}>
      <div style={{ display: "grid", gap: 16 }}>
        <form onSubmit={onCreateSection} style={{ display: "flex", gap: 8 }}>
          <label htmlFor={newSectionId} className="ed-visually-hidden">
            新分区名称
          </label>
          <input
            id={newSectionId}
            className="ed-input"
            required
            value={newSectionName}
            placeholder="输入新分区名称..."
            onChange={(e) => setNewSectionName(e.target.value)}
          />
          <EdButton type="submit" variant="primary">新增</EdButton>
        </form>

        {sections.length === 0 ? (
          <div className="ed-empty">当前帖子频道暂无分区</div>
        ) : (
          <div style={{ display: "grid", gap: 10 }}>
            {sections.map((sec) => (
              <div
                key={sec.id}
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  padding: "10px 12px",
                  borderRadius: 12,
                  border: "1px solid var(--rule)",
                  background: "rgba(255, 255, 255, 0.025)",
                }}
              >
                <input
                  className="ed-input"
                  aria-label={`分区 ${sec.id} 名称`}
                  value={sectionDrafts[sec.id] ?? sec.name}
                  onChange={(e) => setSectionDrafts((prev) => ({ ...prev, [sec.id]: e.target.value }))}
                />
                <EdButton size="sm" variant="ghost" onClick={() => onSaveSection(sec)}>
                  保存
                </EdButton>
                <EdButton size="sm" variant="danger" onClick={() => onDeleteSection(sec)}>
                  删除
                </EdButton>
              </div>
            ))}
          </div>
        )}
      </div>
    </SlideSheet>
  );
}

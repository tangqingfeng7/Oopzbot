import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import { Check, Gamepad2, Search, X } from "lucide-react";
import { closeTopLayerDialog } from "../../components/EditorialPrimitives";
import type { GameIcon } from "../../lib/types";

export function GameIconPickerDialog({
  open,
  icons,
  selectedId,
  onSelect,
  onClose,
}: {
  open: boolean;
  icons: GameIcon[];
  selectedId: number;
  onSelect: (gameId: number) => void;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<"all" | "named" | "unnamed">("all");

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      dialog.removeAttribute("data-closing");
      setQuery("");
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      void closeTopLayerDialog(dialog);
    }
  }, [open]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const handleClose = () => {
      dialog.removeAttribute("data-closing");
      dialog.returnValue = "";
      onClose();
    };
    const handleCancel = (e: Event) => {
      e.preventDefault();
      void closeTopLayerDialog(dialog);
    };
    dialog.addEventListener("close", handleClose);
    dialog.addEventListener("cancel", handleCancel);

    if ("closedBy" in HTMLDialogElement.prototype) {
      return () => {
        dialog.removeEventListener("close", handleClose);
        dialog.removeEventListener("cancel", handleCancel);
      };
    }

    const isOutside = (e: PointerEvent) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e)) void closeTopLayerDialog(dialog);
      pressedOutside = false;
    };
    dialog.addEventListener("pointerdown", onDown);
    dialog.addEventListener("pointerup", onUp);
    return () => {
      dialog.removeEventListener("close", handleClose);
      dialog.removeEventListener("cancel", handleCancel);
      dialog.removeEventListener("pointerdown", onDown);
      dialog.removeEventListener("pointerup", onUp);
    };
  }, [onClose]);

  const counts = useMemo(() => {
    let unnamed = 0;
    for (const item of icons) {
      if (item.name.startsWith("游戏 #")) unnamed += 1;
    }
    return { all: icons.length, named: icons.length - unnamed, unnamed };
  }, [icons]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase().replace(/^[#＃]/, "");
    return icons.filter((item) => {
      const isUnnamed = item.name.startsWith("游戏 #");
      if (filter === "named" && isUnnamed) return false;
      if (filter === "unnamed" && !isUnnamed) return false;
      if (!q) return true;
      if (String(item.game_id).includes(q)) return true;
      if (item.name.toLowerCase().includes(q)) return true;
      return (item.aliases ?? []).some((a) => a.toLowerCase().includes(q));
    });
  }, [icons, query, filter]);

  const pick = (gid: number) => {
    onSelect(gid);
    void closeTopLayerDialog(dialogRef.current);
  };

  return (
    <dialog
      ref={dialogRef}
      className="ed-icon-picker"
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <header className="ed-icon-picker__head">
        <div className="ed-icon-picker__head-left">
          <h1 id={titleId} className="ed-icon-picker__title">选择官方游戏图标</h1>
          <span className="ed-tag ed-tag--muted">共 {icons.length} 个</span>
        </div>
        <button
          type="button"
          className="ed-sheet__close"
          onClick={() => void closeTopLayerDialog(dialogRef.current)}
          aria-label="关闭"
        >
          <X size={15} />
        </button>
      </header>

      <div className="ed-icon-picker__toolbar">
        <div className="ed-icon-picker__search">
          <Search size={15} className="ed-icon-picker__search-ico" aria-hidden="true" />
          <input
            type="search"
            autoFocus
            className="ed-input ed-icon-picker__search-input"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索游戏名、别名或编号（如：原神 / ys / 鸣潮 / 36669）..."
          />
          {query && (
            <button
              type="button"
              className="ed-icon-picker__search-clear"
              onClick={() => setQuery("")}
              aria-label="清空搜索"
            >
              <X size={14} />
            </button>
          )}
        </div>

        <div className="ed-icon-picker__filters">
          <div className="ed-icon-picker__tabs" role="tablist" aria-label="图标分类">
            {([
              ["all", `全部 (${counts.all})`],
              ["named", `已命名 (${counts.named})`],
              ["unnamed", `编号图 (${counts.unnamed})`],
            ] as const).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={filter === key}
                className={`ed-icon-picker__tab${filter === key ? " is-active" : ""}`}
                onClick={() => setFilter(key)}
              >
                {label}
              </button>
            ))}
          </div>

          <button
            type="button"
            className={`ed-btn ed-btn--sm ed-btn--ghost${selectedId === 0 ? " is-selected" : ""}`}
            onClick={() => pick(0)}
          >
            <Gamepad2 size={14} />
            <span>恢复默认手柄 (#0)</span>
          </button>
        </div>
      </div>

      <div className="ed-icon-picker__body">
        {filtered.length === 0 ? (
          <div className="ed-empty" style={{ padding: "48px 16px" }}>
            没有匹配「{query}」的图标，也可以直接在外面输入任意数字编号在线探测。
          </div>
        ) : (
          <div className="ed-icon-picker__grid">
            {filtered.map((item) => {
              const active = item.game_id === selectedId;
              return (
                <button
                  key={item.game_id}
                  type="button"
                  className={`ed-icon-tile${active ? " is-selected" : ""}`}
                  onClick={() => pick(item.game_id)}
                  title={`${item.name} (#${item.game_id})`}
                >
                  {active && (
                    <span className="ed-icon-tile__check" aria-hidden="true">
                      <Check size={12} />
                    </span>
                  )}
                  <img
                    className="ed-icon-tile__img"
                    src={item.icon_url}
                    alt=""
                    width={56}
                    height={56}
                    loading="lazy"
                    decoding="async"
                  />
                  <span className="ed-icon-tile__name">{item.name}</span>
                  <span className="ed-icon-tile__id">#{item.game_id}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </dialog>
  );
}

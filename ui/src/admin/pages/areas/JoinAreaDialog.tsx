import React, { useEffect, useId, useRef, useState } from "react";
import { X } from "lucide-react";
import { closeTopLayerDialog, EdButton } from "../../components/EditorialPrimitives";
import { apiReq } from "../../lib/api";
import { errorMessage, type JoinAreaResponse } from "../../lib/types";

export function JoinAreaDialog({
  open,
  onClose,
  onJoined,
}: {
  open: boolean;
  onClose: () => void;
  onJoined: (areaId: string, message: string) => Promise<void> | void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      dialog.removeAttribute("data-closing");
      setInput("");
      setErr("");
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

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = input.trim();
    if (!trimmed) {
      setErr("请输入域 ID、数字域号或邀请链接");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      const res = await apiReq<JoinAreaResponse>("/admin/api/areas/join", {
        method: "POST",
        body: JSON.stringify({ area: trimmed }),
      });
      await closeTopLayerDialog(dialogRef.current);
      await onJoined(res.area || "", res.message || "Bot 已加入该域");
    } catch (error: unknown) {
      setErr(errorMessage(error, "加入域失败"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="ed-join-dialog"
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <header className="ed-icon-picker__head">
        <div className="ed-icon-picker__head-left">
          <h1 id={titleId} className="ed-icon-picker__title">加入新域</h1>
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

      <form className="ed-join-dialog__body" onSubmit={submit}>
        <div className="ed-field">
          <label className="ed-field__label" htmlFor={`${titleId}-input`}>域 ID / 数字域号 / 邀请链接</label>
          <input
            id={`${titleId}-input`}
            autoFocus
            className="ed-input"
            value={input}
            disabled={busy}
            placeholder="例如：01M0TBKS...、603840324 或 https://oopz.cn/i/xxxx"
            onChange={(e) => {
              setInput(e.target.value);
              if (err) setErr("");
            }}
          />
        </div>
        <div className="ed-mono-sub" style={{ marginTop: 0, lineHeight: 1.6 }}>
          支持直接填 Oopz 内部域 ID、客户端显示的纯数字域号，或完整邀请链接；加入后会自动切换到该域。
        </div>
        {err && <div className="ed-join-dialog__err" role="alert">{err}</div>}
        <div className="ed-join-dialog__foot">
          <EdButton variant="ghost" disabled={busy} onClick={() => void closeTopLayerDialog(dialogRef.current)}>取消</EdButton>
          <EdButton type="submit" variant="primary" disabled={busy || !input.trim()}>
            {busy ? "加入中..." : "确认加入"}
          </EdButton>
        </div>
      </form>
    </dialog>
  );
}

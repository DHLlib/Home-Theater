import { useEffect, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { CloseIcon } from "./icons";

interface OpsDrawerProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  /** 宽抽屉用于图表与完整任务列表；窄抽屉用于运行日志。 */
  size?: "md" | "lg";
}

/**
 * 运维页的次级面板：需要宽度、但不需要常驻的信息（全部任务 / 运行日志 / 趋势）
 * 从右滑出，主界面保持满屏不滚动。
 */
export default function OpsDrawer({
  open,
  title,
  onClose,
  children,
  size = "md",
}: OpsDrawerProps) {
  const panelRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onClose();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    closeRef.current?.focus();
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose, open]);

  if (!open) return null;

  return createPortal(
    <div className="ops-drawer-root">
      <div className="ops-drawer-scrim" onClick={onClose} aria-hidden="true" />
      <div
        className={`ops-drawer ops-drawer-${size}`}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        ref={panelRef}
        tabIndex={-1}
      >
        <header className="ops-drawer-head">
          <h2>{title}</h2>
          <button
            type="button"
            className="ops-icon-btn"
            aria-label="关闭"
            title="关闭"
            ref={closeRef}
            onClick={onClose}
          >
            <CloseIcon />
          </button>
        </header>
        <div className="ops-drawer-body">{children}</div>
      </div>
    </div>,
    document.body
  );
}

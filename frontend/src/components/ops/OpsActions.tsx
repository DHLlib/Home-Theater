import { useEffect, useRef, useState } from "react";
import { ActivityIcon, MoreIcon, PlusIcon, RadarIcon, UploadIcon, DownloadIcon } from "./icons";

type Speed = "eco" | "normal" | "fast";

interface CleanupActionProps {
  speed: Speed;
  onSpeedChange: (speed: Speed) => void;
  busy: boolean;
  disabled: boolean;
  onStart: () => void;
}

const SPEEDS: { value: Speed; label: string }[] = [
  { value: "eco", label: "省流" },
  { value: "normal", label: "标准" },
  { value: "fast", label: "快速" },
];

/**
 * 清理动作 = 主按钮 + 速度档位。档位收进按钮组尾部的弹出层，
 * 页头只保留一行动作，不再被一条滑动条撑高。
 */
export function CleanupAction({
  speed,
  onSpeedChange,
  busy,
  disabled,
  onStart,
}: CleanupActionProps) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const label = SPEEDS.find((item) => item.value === speed)?.label ?? "省流";

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <div className="ops-cleanup" ref={rootRef}>
      <button
        type="button"
        className="btn btn-danger ops-cleanup-main"
        disabled={disabled || busy}
        title={disabled ? "请先添加采集站" : undefined}
        onClick={onStart}
      >
        {busy ? "清理进行中…" : "清理失效资源"}
      </button>
      <button
        type="button"
        className="btn btn-danger ops-cleanup-speed"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={`清理速度 ${label}`}
        title={`清理速度：${label}`}
        disabled={disabled || busy}
        onClick={() => setOpen((value) => !value)}
      >
        <span>{label}</span>
        <svg
          viewBox="0 0 24 24"
          width={12}
          height={12}
          fill="none"
          stroke="currentColor"
          strokeWidth={2}
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <polyline points="6 9 12 15 18 9" />
        </svg>
      </button>
      {open && (
        <div className="ops-speed-pop" role="dialog" aria-label="清理速度">
          <div className="ops-speed-pop-head">
            <span>清理速度</span>
            <strong>{label}</strong>
          </div>
          <div className="ops-speed-seg" role="radiogroup" aria-label="清理速度">
            {SPEEDS.map((item) => (
              <button
                key={item.value}
                type="button"
                role="radio"
                aria-checked={item.value === speed}
                className="ops-speed-seg-item"
                onClick={() => onSpeedChange(item.value)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <p className="ops-speed-pop-note">
            下一次清理生效，正在运行的任务不受影响。
          </p>
        </div>
      )}
    </div>
  );
}

interface SiteActionsProps {
  probeBusy: boolean;
  probeDone: number;
  probeTotal: number;
  disabled: boolean;
  addDisabled: boolean;
  onProbe: () => void;
  onSniff: () => void;
  onImport: () => void;
  onExport: () => void;
  onAdd: () => void;
  onMore: () => void;
}

/** 采集站的四个次要动作 + 添加站点，总览卡片脚和采集站工具条共用。 */
export function SiteActions({
  probeBusy,
  probeDone,
  probeTotal,
  disabled,
  addDisabled,
  onProbe,
  onSniff,
  onImport,
  onExport,
  onAdd,
  onMore,
}: SiteActionsProps) {
  return (
    <>
      <button
        type="button"
        className="ops-tool-btn"
        disabled={disabled || probeBusy}
        onClick={onProbe}
      >
        <ActivityIcon />
        {probeBusy ? `检测中 ${probeDone}/${probeTotal}` : "批量检测"}
      </button>
      <button type="button" className="ops-tool-btn" disabled={disabled} onClick={onSniff}>
        <RadarIcon />
        批量嗅探
      </button>
      <span className="ops-tool-divider" aria-hidden="true" />
      <button type="button" className="ops-tool-btn" disabled={disabled} onClick={onImport}>
        <UploadIcon />
        导入站点
      </button>
      <button type="button" className="ops-tool-btn" disabled={disabled} onClick={onExport}>
        <DownloadIcon />
        导出站点
      </button>
      <button type="button" className="ops-add-site" disabled={addDisabled} onClick={onAdd}>
        <PlusIcon />
        添加站点
      </button>
      <button
        type="button"
        className="ops-icon-btn ops-more"
        aria-label="更多站点操作"
        title="更多站点操作"
        onClick={onMore}
      >
        <MoreIcon />
      </button>
    </>
  );
}

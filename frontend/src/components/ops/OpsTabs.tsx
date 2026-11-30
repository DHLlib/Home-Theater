import type { KeyboardEvent } from "react";

export type OpsView = "overview" | "sites" | "tasks" | "logs";

const VIEWS: { id: OpsView; label: string }[] = [
  { id: "overview", label: "总览" },
  { id: "sites", label: "采集站" },
  { id: "tasks", label: "任务" },
  { id: "logs", label: "日志" },
];

interface OpsTabsProps {
  value: OpsView;
  onChange: (view: OpsView) => void;
}

export default function OpsTabs({ value, onChange }: OpsTabsProps) {
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const current = VIEWS.findIndex((view) => view.id === value);
    let next = current;
    if (event.key === "ArrowRight") next = (current + 1) % VIEWS.length;
    else if (event.key === "ArrowLeft") next = (current - 1 + VIEWS.length) % VIEWS.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = VIEWS.length - 1;
    else return;
    event.preventDefault();
    const nextView = VIEWS[next].id;
    onChange(nextView);
    document.getElementById(`ops-tab-${nextView}`)?.focus();
  };

  return (
    <div className="ops-tabs" role="tablist" aria-label="运维栏目" onKeyDown={onKeyDown}>
      {VIEWS.map((view) => (
        <button
          type="button"
          role="tab"
          id={`ops-tab-${view.id}`}
          aria-selected={value === view.id}
          aria-controls={`ops-panel-${view.id}`}
          tabIndex={value === view.id ? 0 : -1}
          className="ops-tab"
          key={view.id}
          onClick={() => onChange(view.id)}
        >
          {view.label}
        </button>
      ))}
    </div>
  );
}

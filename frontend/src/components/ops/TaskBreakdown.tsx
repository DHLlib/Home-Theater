import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { listMaintenanceTasks } from "../../api/maintenance";
import type { MaintenanceJob, MaintenanceState } from "../../types";
import { formatNumber, stateLabel, stateTone } from "./ops";

interface TaskListProps {
  job: MaintenanceJob;
  active: boolean;
}

function TaskList({ job, active }: TaskListProps) {
  const tasksQuery = useQuery({
    queryKey: ["maintenance", "tasks", job.id],
    queryFn: () => listMaintenanceTasks(job.id),
    staleTime: 2000,
    refetchInterval: active ? 2000 : false,
  });
  const tasks = tasksQuery.data ?? [];

  if (tasksQuery.isLoading) {
    return <div className="ops-subtasks-empty">加载中…</div>;
  }
  if (tasksQuery.isError) {
    return <div className="ops-subtasks-empty">站点任务加载失败</div>;
  }
  if (tasks.length === 0) {
    return <div className="ops-subtasks-empty">暂无站点任务</div>;
  }
  return (
    <div className="ops-subtasks-list">
      {tasks.map((task) => (
        <div className="ops-subtasks-row" key={task.id}>
          <span className="ops-subtasks-name">
            {task.site_name || (task.site_id != null ? `站点${task.site_id}` : "全部站点")}
          </span>
          <span className={`ops-state is-${stateTone(task.state as MaintenanceState)}`}>
            {stateLabel(task.state)}
          </span>
          {task.progress_total > 0 && (
            <span className="ops-subtasks-progress">
              {formatNumber(task.progress_completed)}/{formatNumber(task.progress_total)}
            </span>
          )}
          {task.error && <span className="ops-subtasks-error">{task.error}</span>}
        </div>
      ))}
    </div>
  );
}

interface TaskBreakdownProps {
  job: MaintenanceJob;
}

export default function TaskBreakdown({ job }: TaskBreakdownProps) {
  const [open, setOpen] = useState(false);
  const active = ["queued", "waiting", "running"].includes(job.state);

  return (
    <details
      className="ops-subtasks"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>站点任务</summary>
      {open && <TaskList job={job} active={active} />}
    </details>
  );
}

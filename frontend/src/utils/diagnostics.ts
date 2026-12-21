import type { TaskState } from "../api/types";

/**
 * 任务是否有可展示的诊断数据。
 *
 * Dashboard 的卡片判据与面板内部的 `hasAny` 判据必须是同一份：这里只列 4 个
 * 字段（diagnostic_summary/report、heal_status、confidence_stats），而面板
 * 还会看 gate_verdicts / processor_reports / toc_ir_records / repair_records，
 * 两边不一致就会出现「卡片显示有诊断、点开却是空面板」或反之。
 *
 * 单独放在 utils 里而不是 DiagnosticsPanel：Dashboard 静态导入它时不能把
 * 整个面板（含 antd 组件与预览逻辑）拉进首屏 chunk，否则懒加载形同虚设。
 */
export function hasDiagnostics(task: TaskState): boolean {
  return Boolean(
    task.diagnostic_report ||
      task.heal_status ||
      (task.repair_records && task.repair_records.length > 0) ||
      task.confidence_stats ||
      task.gate_verdicts ||
      task.processor_reports ||
      task.toc_ir_records,
  );
}

/** Chinese-friendly labels for tools, statuses, and risk levels. */

interface ToolLabel {
  icon: string;
  label: string;
}

const TOOL_LABELS: Record<string, ToolLabel> = {
  "file.write_markdown": { icon: "📝", label: "写入文件" },
  "file.read": { icon: "📄", label: "读取文件" },
  "file.write": { icon: "📝", label: "写入文件" },
  "file.delete": { icon: "🗑", label: "删除文件" },
  "file.move": { icon: "📦", label: "移动文件" },
  "file.copy": { icon: "📋", label: "复制文件" },
  "file.list": { icon: "📂", label: "查看目录" },
  "file.mkdir": { icon: "📁", label: "创建目录" },
  "exec.command": { icon: "⚡", label: "执行命令" },
  "exec.quick_command": { icon: "⚡", label: "快速命令" },
  "exec.background_command": { icon: "🔄", label: "后台命令" },
  "web.search": { icon: "🔍", label: "搜索网页" },
  "web.fetch": { icon: "🌐", label: "抓取网页" },
  "web.browser_read": { icon: "🌐", label: "浏览器读取" },
  "memory.search": { icon: "🧠", label: "检索记忆" },
  "memory.upsert": { icon: "💾", label: "写入记忆" },
  "memory.probe": { icon: "🔍", label: "探测记忆" },
  "memory.merge": { icon: "🔗", label: "合并记忆" },
  "system.info": { icon: "💻", label: "系统信息" },
  "system.list_processes": { icon: "📊", label: "查看进程" },
  "system.kill_process": { icon: "⛔", label: "终止进程" },
  "notification.send": { icon: "🔔", label: "发送通知" },
  "schedule.reminder": { icon: "⏰", label: "设置提醒" },
  "code.run": { icon: "🐍", label: "运行代码" },
  "code.analyze": { icon: "🔬", label: "分析代码" },
  "data.query": { icon: "🗄", label: "查询数据" },
  "data.transform": { icon: "🔄", label: "转换数据" },
};

const STATUS_LABELS: Record<string, { label: string; icon: string }> = {
  pending: { label: "等待中", icon: "⏳" },
  planning: { label: "规划中", icon: "🧠" },
  executing: { label: "执行中", icon: "⚡" },
  awaiting_approval: { label: "待审批", icon: "⚠️" },
  completed: { label: "已完成", icon: "✅" },
  failed: { label: "失败", icon: "❌" },
  cancelled: { label: "已取消", icon: "🚫" },
  unknown_outcome: { label: "结果未知", icon: "❓" },
};

const RISK_LABELS: Record<string, { label: string; color: string }> = {
  low: { label: "低风险", color: "var(--success)" },
  medium: { label: "中风险", color: "var(--warning)" },
  high: { label: "高风险", color: "var(--danger)" },
  critical: { label: "极高风险", color: "var(--danger)" },
};

export function toolLabel(toolName: string): ToolLabel {
  return TOOL_LABELS[toolName] ?? { icon: "🔧", label: toolName };
}

export function statusLabel(status: string): { label: string; icon: string } {
  return STATUS_LABELS[status] ?? { label: status, icon: "•" };
}

export function riskLabel(risk: string): { label: string; color: string } {
  return RISK_LABELS[risk] ?? { label: risk, color: "var(--ink-secondary)" };
}

export function formatTime(date: Date | string): string {
  const d = typeof date === "string" ? new Date(date) : date;
  return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

export function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.floor(ms / 60000)}m${Math.round((ms % 60000) / 1000)}s`;
}

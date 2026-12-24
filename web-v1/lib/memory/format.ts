// 后端把时间存成 UTC 的 `YYYY-MM-DD HH:MM:SS`（SQLite 的 CURRENT_TIMESTAMP）。
// 直接 `new Date("2026-11-29 06:00:00")` 在 Safari / Firefox 里会解析失败，
// 所以必须手动补 `T` 与 `Z`——这是列表里最容易出现「时间显示成 Invalid Date」的地方。

function parse(value: string): Date | null {
  const parsed = new Date(value.replace(" ", "T") + "Z");
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

export function formatMemoryTime(value: string): string {
  const date = parse(value);
  if (!date) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

// 列表里用相对时间：记忆的新鲜度比绝对时刻更有意义。
export function formatRelative(value: string): string {
  const date = parse(value);
  if (!date) return value;
  const seconds = Math.floor((Date.now() - date.getTime()) / 1000);
  if (seconds < 60) return "刚刚";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
  if (seconds < 86400 * 30) return `${Math.floor(seconds / 86400)} 天前`;
  return date.toLocaleDateString("zh-CN");
}

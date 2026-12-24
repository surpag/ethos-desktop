/**
 * 与 Electron preload 桥的约定。
 *
 * 这两个类型必须与 `desktop/src/main/browser/types.ts` 保持一致——那一边是权威定义。
 * 之所以不共享一份：`web-v1` 与 `desktop` 是两个独立的 tsconfig/构建单元，
 * 为了一个类型去建 workspace 间的路径映射，会把前端构建耦合到 Electron 的类型解析上。
 * 代价是改字段要同时改两处，阶段 4 接 Python 时会加一条契约测试盯住。
 */

export type BrowserTabState = {
  tabId: string;
  url: string;
  title: string;
  loading: boolean;
  crashed: boolean;
  lastError: string;
  /** 策略拦截提示（下载、非 http(s) 导航等）。 */
  notice: string;
};

export type BrowserControlState = {
  owner: "user" | "agent";
  /** 持有控制权的 Agent run；用户控制时为 null。 */
  requestId: string | null;
};

export type BrowserState = {
  tabs: BrowserTabState[];
  activeTabId: string | null;
  canGoBack: boolean;
  canGoForward: boolean;
  visible: boolean;
  control: BrowserControlState;
};

export type BrowserCommandError = { code: string; message: string };

type RawResult = { ok: true; result: unknown } | { ok: false; error: BrowserCommandError };

export interface BrowserBridge {
  command(method: string, params?: Record<string, unknown>): Promise<RawResult>;
  onState(listener: (state: BrowserState) => void): () => void;
  /** 用户按 Ctrl+Shift+B：切换面板显隐。 */
  onToggleRequest(listener: () => void): () => void;
  /**
   * Agent 请求展开面板：单向、幂等，面板已打开时保持打开。
   *
   * 与 `onToggleRequest` 分开是刻意的——Agent 说「我要给你看这一页」，
   * 不是「帮我把面板切一下」。
   */
  onOpenRequest(listener: () => void): () => void;
}

export const EMPTY_BROWSER_STATE: BrowserState = {
  tabs: [],
  activeTabId: null,
  canGoBack: false,
  canGoForward: false,
  visible: false,
  control: { owner: "user", requestId: null },
};

/** 本地文件路径桥（`desktop/src/preload.ts` 里的 `ethosFiles`）。 */
export interface FilesBridge {
  pathForFile(file: File): string;
  pickDirectory(): Promise<string>;
}

/** 非桌面环境（浏览器里跑 `next dev`）时为 null，UI 据此降级而不是崩。 */
export function getBrowserBridge(): BrowserBridge | null {
  if (typeof window === "undefined") return null;
  const bridge = (window as unknown as { ethosBrowser?: BrowserBridge }).ethosBrowser;
  return bridge ?? null;
}

/**
 * 调用浏览器命令并拆掉 `{ok, error}` 外壳。
 *
 * 失败统一抛 `Error`（message 带上 code），调用方只需 `try/catch`；
 * 不把 `{ok:false}` 当正常返回值往上传，是因为 UI 里每处都判断一次 `ok` 极易漏。
 */
export async function browserCommand<T = unknown>(
  method: string,
  params?: Record<string, unknown>,
): Promise<T> {
  const bridge = getBrowserBridge();
  if (!bridge) throw new Error("内置浏览器需要在桌面应用中使用");
  const response = await bridge.command(method, params);
  if (!response.ok) {
    const error = new Error(`${response.error.message}（${response.error.code}）`);
    throw error;
  }
  return response.result as T;
}

/**
 * `File` → 用户机器上的绝对路径；拿不到时返回空串。
 *
 * 空串是**正常返回值**，不是错误：浏览器预览（`next dev`）、被安全策略拦下的拖拽、
 * 合成出来的 `File`（比如粘贴板图片）都没有磁盘落点。调用方拿到空串必须回退到
 * 上传，而不是把空串当路径交出去——后端会以「相对路径」为由整体拒掉这批附件。
 */
export function localPathForFile(file: File): string {
  if (typeof window === "undefined") return "";
  const bridge = (window as unknown as { ethosFiles?: FilesBridge }).ethosFiles;
  if (!bridge) return "";
  try {
    return (bridge.pathForFile(file) ?? "").trim();
  } catch {
    return "";
  }
}

/**
 * 弹系统目录选择框，返回绝对路径；非桌面环境或用户取消时返回 `null`。
 *
 * `null` 与「空串路径」是两件事：前者要回退到浏览器上传流程，后者会带着一个
 * 空路径去做后端校验。这里统一收敛成 `null`，调用方只需要判一个值。
 *
 * 旧版 preload 没有这个方法（用户可能只更新了前端），所以调用本身也要
 * try/catch——`bridge.pickDirectory` 不存在时抛的是 TypeError，不是 reject。
 */
export async function pickLocalDirectory(): Promise<string | null> {
  if (typeof window === "undefined") return null;
  const bridge = (window as unknown as { ethosFiles?: FilesBridge }).ethosFiles;
  if (!bridge) return null;
  try {
    const picked = await bridge.pickDirectory();
    return picked?.trim() || null;
  } catch {
    return null;
  }
}

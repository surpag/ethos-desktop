import { contextBridge, ipcRenderer, webUtils, type IpcRendererEvent } from "electron";

/**
 * 主窗口与 Electron Main 之间唯一的桥。
 *
 * 三条原则，别为了「少写一个方法」破坏它们：
 * 1. **不暴露通用 `invoke`**：只暴露 `command(method, params)`，方法名由主进程白名单
 *    校验。暴露通用 invoke 等于把整个 ipcMain 面交给页面。
 * 2. **不暴露 `require` / `process` / 任何 Node 对象**：`contextIsolation` 已经隔离了
 *    上下文，这里只过去纯函数。
 * 3. **返回值只走结构化数据**：不传 Error 实例、不传函数、不传 Buffer，
 *    跨桥序列化会静默降级成 `{}`，排查起来很浪费时间。
 *
 * 注意：这份 preload 只挂在**主窗口**上。浏览器标签页的 webContents 明确不注入任何
 * preload —— 网页拿不到这里的任何东西。
 */

type BrowserCommandResult =
  | { ok: true; result: unknown }
  | { ok: false; error: { code: string; message: string } };

const browserApi = {
  command(method: string, params?: Record<string, unknown>): Promise<BrowserCommandResult> {
    return ipcRenderer.invoke("browser:command", { method, params });
  },
  /** 订阅主进程下发的整份浏览器状态；返回取消订阅函数。 */
  onState(listener: (state: unknown) => void): () => void {
    const wrapped = (_event: IpcRendererEvent, state: unknown) => listener(state);
    ipcRenderer.on("browser:state", wrapped);
    return () => {
      ipcRenderer.removeListener("browser:state", wrapped);
    };
  },
  /** 窗口内快捷键（Ctrl+Shift+B）要求切换面板，由 React 决定显隐。 */
  onToggleRequest(listener: () => void): () => void {
    const wrapped = () => listener();
    ipcRenderer.on("browser:toggle-request", wrapped);
    return () => {
      ipcRenderer.removeListener("browser:toggle-request", wrapped);
    };
  },
  /**
   * Agent 请求展开面板（单向、幂等）。
   *
   * 与 `onToggleRequest` 分开是刻意的：toggle 的语义是「用户想切换」，
   * Agent 的语义是「我需要用户看见这一页」，绝不能在面板已打开时把它关掉。
   */
  onOpenRequest(listener: () => void): () => void {
    const wrapped = () => listener();
    ipcRenderer.on("browser:open-request", wrapped);
    return () => {
      ipcRenderer.removeListener("browser:open-request", wrapped);
    };
  },
};

contextBridge.exposeInMainWorld("ethosBrowser", browserApi);

/**
 * 本地文件路径桥：用户选中的 File → 真实路径。
 *
 * 只把「一个 File 对象」换成一个字符串，**不读文件内容、不落盘**。附件权限由
 * 后端按 run 一次性授权（`sandbox/attachments.py`），这里不是边界，只是取值。
 *
 * 拿不到路径时返回空串而不是抛异常：浏览器里预览的虚拟项、被拦截的拖拽都会
 * 走到这里，抛出去会让整个选择动作失败，而正确处置是回退到传统上传。
 */
const filesApi = {
  pathForFile(file: File): string {
    try {
      return webUtils.getPathForFile(file) ?? "";
    } catch {
      return "";
    }
  },
  /**
   * 弹系统目录选择框，返回选中的绝对路径；取消返回空串。
   *
   * 只有这一条：**选一个目录**。不提供列目录、读文件的能力——路径拿去给后端
   * 建工作区联接，读不读得到由后端的路径校验说话。
   *
   * 用系统对话框而不是让页面枚举 8 万个 File：枚举本身就要几十秒，而且拿到的
   * 是一堆没有落点的文件对象。
   */
  pickDirectory(): Promise<string> {
    return ipcRenderer.invoke("files:pick-directory");
  },
};

contextBridge.exposeInMainWorld("ethosFiles", filesApi);

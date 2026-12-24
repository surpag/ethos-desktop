/**
 * 浏览器面板的显隐与初始化决策。
 *
 * 这两件事都不依赖 React，抽出来是为了能被 `node --test` 直接覆盖：
 * 面板相关的 bug 大多是「谁先看到状态」的时序问题，靠肉眼看组件很难复现。
 *
 * 单一真相源仍在 `ChatPage` 的两个 state 上；这里只负责「该变成什么」，
 * 不持有任何状态。
 */

import type { BrowserState } from "./bridge";

/**
 * Agent 请求展开面板时，两个面板槽位应变成什么。
 *
 * 三条约束：
 * 1. **单向**：`browserOpen` 只置 true。Agent 说「我要给你看这一页」，
 *    不是「帮我把面板切一下」——面板已打开时绝不能关掉。
 * 2. **幂等**：重复请求得到同一个结果。
 * 3. **互斥**：右侧槽位只有一个，Sandbox 必须让位，否则原生网页视图会盖住文件树。
 */
export function openRequestPatch(): { browserOpen: true; sandboxOpen: false } {
  return { browserOpen: true, sandboxOpen: false };
}

/**
 * 面板展开时是否需要补一个默认标签页。
 *
 * 入参必须是**刚从主进程取回**的状态，而不是 React 里的推送副本：
 * Agent 可能在同一时刻创建了目标标签页，推送还在路上时按旧状态判断，
 * 就会多建一个空白页。
 *
 * 取不到状态时返回 false：宁可不建，也不要凭猜测建一个空白页。
 */
export function shouldCreateDefaultTab(
  state: Pick<BrowserState, "tabs"> | null | undefined,
): boolean {
  if (!state || !Array.isArray(state.tabs)) return false;
  return state.tabs.length === 0;
}

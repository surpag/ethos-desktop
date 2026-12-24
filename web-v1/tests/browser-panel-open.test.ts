/**
 * Agent 主动展开面板的两条纯逻辑（`lib/browser/panel-init.ts`）。
 *
 *   node --test tests/browser-panel-open.test.ts
 *
 * 面板 bug 几乎全是时序问题，靠肉眼看组件很难复现，所以把「该变成什么」
 * 抽成纯函数单独锁住：
 *   1. 展开请求是**单向**的——面板已打开时不能关掉；
 *   2. 默认标签页要按**主进程权威状态**判断——Agent 刚建好的 Tab 不能被当成
 *      「没有标签页」而多补一个空白页。
 */
import test from "node:test";
import assert from "node:assert/strict";

import { openRequestPatch, shouldCreateDefaultTab } from "../lib/browser/panel-init.ts";
import type { BrowserTabState } from "../lib/browser/bridge.ts";

function tab(tabId: string): BrowserTabState {
  return {
    tabId,
    url: `https://example.com/${tabId}`,
    title: "示例",
    loading: false,
    crashed: false,
    lastError: "",
    notice: "",
  };
}

test("展开请求：打开浏览器并让 Sandbox 让位", () => {
  assert.deepEqual(openRequestPatch(), { browserOpen: true, sandboxOpen: false });
});

test("展开请求是幂等的：重复触发结果不变（已打开时绝不关闭）", () => {
  const first = openRequestPatch();
  const second = openRequestPatch();
  assert.equal(first.browserOpen, true);
  assert.deepEqual(second, first);
  // 单向语义：结果里不该出现「切换」这种依赖当前值的动作。
  assert.equal("toggle" in (first as Record<string, unknown>), false);
});

test("默认标签页：权威状态已有标签页时不补空白页", () => {
  // Agent 刚建好目标 Tab，React 手里的推送副本可能还是 0 个——按权威状态判断。
  assert.equal(shouldCreateDefaultTab({ tabs: [tab("tab_1")] }), false);
});

test("默认标签页：权威状态确实为 0 个标签页时才补", () => {
  assert.equal(shouldCreateDefaultTab({ tabs: [] }), true);
});

test("默认标签页：拿不到状态时不猜（宁可不建也不留空白页）", () => {
  assert.equal(shouldCreateDefaultTab(null), false);
  assert.equal(shouldCreateDefaultTab(undefined), false);
  assert.equal(
    shouldCreateDefaultTab({ tabs: undefined } as unknown as { tabs: BrowserTabState[] }),
    false,
  );
});

"""Agent 主动展开面板的 E2E 探针：真实 `BrowserToolSet` → 真实 Electron RPC。

由 `desktop/scripts/spikes/agent-open-smoke.cjs` 拉起。按 `AGENT_OPEN_PHASE` 分阶段，
因为「面板关着 / 面板已开 / 已有标签页」这些前置条件要由 Electron 主进程先布置好：

- `cold`  ：初始零标签页、面板关闭 → open_url 必须成功（自动建页）→ 快照 → 真实点击
- `reuse` ：面板关闭但已有标签页 → open_url 复用同一个 tabId
- `again` ：面板已打开 → open_url 再次导航，不应产生重复标签页
- `fail`  ：目标端口没监听 → 返回真实错误 `navigation_failed`

输出最后一行 `AGENT_OPEN_PROBE {json}`。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from edith_backend.internal.browser import BrowserService, BrowserToolSet  # noqa: E402


async def run() -> dict:
    origin = os.environ.get("AGENT_OPEN_ORIGIN", "").strip().rstrip("/")
    phase = os.environ.get("AGENT_OPEN_PHASE", "cold").strip() or "cold"
    run_id = os.environ.get("AGENT_OPEN_RUN_ID", "agent-open-run").strip() or "agent-open-run"
    expected_tab = os.environ.get("AGENT_OPEN_EXPECT_TAB", "").strip()
    dead_url = os.environ.get("AGENT_OPEN_DEAD_URL", "").strip()

    result: dict = {"ok": False, "phase": phase, "cases": [], "steps": [], "error": ""}
    if not origin:
        result["error"] = "缺少 AGENT_OPEN_ORIGIN"
        return result

    def case(cid: str, name: str, ok: bool, detail=None) -> None:
        item = {"id": cid, "name": name, "ok": bool(ok)}
        if detail is not None:
            item["detail"] = detail
        result["cases"].append(item)

    service = BrowserService()
    tools = BrowserToolSet(service)

    async def call(name: str, arguments: dict | None = None) -> dict:
        raw = await tools.execute(
            name, arguments or {}, "e2e-user", "e2e-session", request_id=run_id
        )
        data = json.loads(raw)
        result["steps"].append({"tool": name, "args": arguments, "result": data})
        return data

    async def snapshot_with_elements(minimum: int = 1, tries: int = 25) -> dict:
        """重试取快照直到拿到元素。

        面板展开到上报视口矩形之间有一个很小的窗口：视图仍是 0×0 时，页面里
        所有元素的 rect 都是 0，快照会是空列表。真实模型调用之间也有延迟，
        这里用**有限次重试**把这个窗口吃掉，而不是断言一次就中。
        """
        last: dict = {}
        for _ in range(tries):
            last = await call("browser_get_page_snapshot")
            elements = last.get("elements")
            if isinstance(elements, list) and len(elements) >= minimum:
                return last
            await asyncio.sleep(0.1)
        return last

    def find(snapshot: dict, name_part: str) -> dict | None:
        for item in snapshot.get("elements") or []:
            if name_part in str(item.get("name") or ""):
                return item
        return None

    try:
        if phase == "cold":
            # 先证明起点真的是「零标签页」：面板关着、没有任何页面可操作。
            empty = await call("browser_get_page_snapshot")
            case(
                "A1",
                "初始状态：没有活动标签页（no_active_tab）",
                empty.get("code") == "no_active_tab",
                empty.get("code") or empty,
            )

            opened = await call("browser_open_url", {"url": f"{origin}/start"})
            case(
                "A2",
                "零标签页下 open_url 自动建页并导航成功",
                bool(opened.get("tabId")) and "/start" in str(opened.get("url") or ""),
                opened,
            )

            snapshot = await snapshot_with_elements(2)
            button = find(snapshot, "点击我")
            case(
                "A3",
                "导航后能取到真实页面快照（含按钮元素）",
                bool(snapshot.get("observationId")) and button is not None,
                {
                    "observationId": snapshot.get("observationId"),
                    "elements": len(snapshot.get("elements") or []),
                },
            )

            clicked = await call(
                "browser_click",
                {
                    "observation_id": snapshot.get("observationId"),
                    "ref": (button or {}).get("ref") or "",
                },
            )
            await asyncio.sleep(0.3)
            after = await call("browser_get_url")
            case(
                "A4",
                "通过 ref 完成一次真实点击，页面状态随之变化",
                clicked.get("clicked") is True and "已点击" in str(after.get("title") or ""),
                {"clicked": clicked.get("clicked"), "title": after.get("title")},
            )

        elif phase == "reuse":
            opened = await call("browser_open_url", {"url": f"{origin}/second"})
            case(
                "A5",
                "面板关闭但已有标签页：复用同一个标签页",
                bool(opened.get("tabId"))
                and opened.get("tabId") == expected_tab
                and "/second" in str(opened.get("url") or ""),
                {"tabId": opened.get("tabId"), "expected": expected_tab, "url": opened.get("url")},
            )

        elif phase == "again":
            opened = await call("browser_open_url", {"url": f"{origin}/start"})
            snapshot = await snapshot_with_elements(1)
            case(
                "A6",
                "面板已打开时再次导航：仍是同一个标签页，页面可操作",
                opened.get("tabId") == expected_tab
                and bool(snapshot.get("observationId"))
                and "/start" in str(opened.get("url") or ""),
                {"tabId": opened.get("tabId"), "url": opened.get("url")},
            )

        elif phase == "fail":
            if not dead_url:
                result["error"] = "缺少 AGENT_OPEN_DEAD_URL"
                return result
            failed = await call("browser_open_url", {"url": dead_url})
            # navigation_failed 是**模型能自救**的失败（本地服务没起 → 先起再重试），
            # 所以它保持 command_error / retryable，而不是 tool_failure。
            case(
                "A7",
                "目标打不开时返回真实错误（navigation_failed，并说明加载失败）",
                failed.get("code") == "navigation_failed"
                and failed.get("kind") == "command_error"
                and "页面加载失败" in str(failed.get("error") or ""),
                failed.get("code") or failed,
            )
        else:
            result["error"] = f"未知阶段：{phase}"
            return result

        result["ok"] = all(item["ok"] for item in result["cases"])
        if not result["ok"]:
            result["error"] = "存在未通过的用例"
    except Exception as error:  # noqa: BLE001 - 探针要把意外变成可读结果
        result["error"] = repr(error)
    finally:
        await service.aclose()
    return result


def main() -> int:
    outcome = asyncio.run(run())
    sys.stdout.write("AGENT_OPEN_PROBE " + json.dumps(outcome, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if outcome.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

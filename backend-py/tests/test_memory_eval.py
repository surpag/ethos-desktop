"""记忆系统的量化基线（阶段 5）。

关于「这是什么、不是什么」，必须先说清楚，否则这些数字会被误读：

- **测的是确定性部分**：规则预筛、去重、冲突处理、召回打分、注入预算。
  这些每一层都不调模型，所以同一个输入永远得到同一个输出，可以当回归基线。
- **不测模型质量**。「这句话值不值得记」由 Judge 判定，Judge 是模型——
  它的准确率只能靠人工标注集 + 真实调用测，成本高且不稳定，不在 CI 里跑。
  所以这里给的是**上限/下限**：规则层的召回率是管线的天花板，
  Judge 再好也捞不回预筛丢掉的句子。

所有指标都用断言固定住。**指标下降就是回归**，即使是「无意的改进」也要先
把这个文件里的数字改掉——否则下一个人无法判断是不是自己弄坏的。
"""

from __future__ import annotations

import asyncio

import aiosqlite

from edith_backend.internal.memory import (
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_SUPERSEDED,
    MemoryRecaller,
    MemoryStore,
    create_schema,
    prescreen,
)

USER = "u-eval"
WORKSPACE = "w-eval"

# ---------------------------------------------------------------- 标注集


#: 应当被记住：用户明确、长期有效的偏好/约定/决策。
POSITIVES = [
    "以后回答我尽量用中文",
    "我习惯用 pnpm，不要给我 npm install 的命令",
    "记住，提交信息统一用英文",
    "我偏好在改动前先看一遍相关文件",
    "这个项目的测试必须用 pytest 跑",
    "这个仓库的日志一律用英文",
    "不要用 tabs，缩进统一用四个空格",
    "以后密钥统一放在 .env 里",
    "以后每个函数都加类型注解",
    "项目的文档始终放在 docs 下",
]

#: 不该被记住：寒暄、一次性指令、提问、没有长期价值的操作请求。
NEGATIVES = [
    "你好",
    "这个项目是怎么部署的？",
    "这次先别管测试了",
    "今天天气不错啊",
    "帮我把这段代码格式化一下",
    "刚才那个报错还在吗？",
    "先跑一下看看",
    "谢谢",
    "本轮不用改文档",
    "能解释一下这个函数吗？",
]


def _message(text: str, index: int) -> dict:
    return {"id": index, "role": "user", "content": text}


# ---------------------------------------------------------------- 1. 规则层


def test_prescreen_recall_and_false_positive_rate() -> None:
    """规则预筛的召回率与误召率。

    这是整条链路的天花板：被这里丢掉的句子，Judge 永远看不到。
    所以召回率必须高（宁多勿漏），误召率交给 Judge 兜（它才是语义判断那一层）。
    """
    kept: list[str] = []
    dropped: list[str] = []
    for index, text in enumerate(POSITIVES, start=1):
        found = prescreen([_message(text, index)])
        (kept if found else dropped).append(text)

    blocked: list[str] = []
    leaked: list[str] = []
    for index, text in enumerate(NEGATIVES, start=100):
        found = prescreen([_message(text, index)])
        (leaked if found else blocked).append(text)

    print(
        f"\n[prescreen] 正样本 {len(kept)}/{len(POSITIVES)} 通过"
        f"，负样本 {len(blocked)}/{len(NEGATIVES)} 被挡住"
    )
    assert not dropped, f"规则层漏掉了这些正样本：{dropped}"
    assert not leaked, f"规则层放过了这些负样本：{leaked}"


# ---------------------------------------------------------------- 2. 召回


#: (查询, 目标记忆内容)。目标必须有字面交集——预测的是「字面召回」不是语义召回。
RECALL_CASES = [
    ("pnpm 装依赖怎么弄", "依赖用 pnpm 管理"),
    ("跑测试用哪个命令", "测试一律用 pytest"),
    ("提交信息写中文还是英文", "提交信息统一用英文"),
    ("密钥放哪里", "密钥统一放在 .env 里"),
    ("函数要不要类型注解", "每个函数都加类型注解"),
    ("文档放在哪个目录", "文档始终放在 docs 下"),
]


async def _store_with(rows: list[str], *, scope: str = "workspace") -> tuple[aiosqlite.Connection, MemoryStore]:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await create_schema(db)
    store = MemoryStore(db)
    for content in rows:
        await store.add(
            USER,
            scope=scope,
            scope_id=WORKSPACE if scope == "workspace" else "",
            content=content,
            category="convention",
        )
    return db, store


def test_recall_hit_rate_at_full_coverage() -> None:
    """命中率：给定的 6 个用例里，目标记忆必须被注入。"""

    async def go() -> None:
        targets = [content for _, content in RECALL_CASES]
        # 目标 + 若干干扰项：干扰项与查询无字面交集，用来检验「不命中就不注入」
        noise = ["数据库迁移先备份", "分支命名用 feature 前缀", "发布前跑一遍 lint"]
        db, store = await _store_with(targets + noise)
        try:
            recaller = MemoryRecaller(store)
            hits = 0
            for query, target in RECALL_CASES:
                result = await recaller.recall(
                    USER, workspace_id=WORKSPACE, query=query
                )
                if target in result.text:
                    hits += 1
                # 干扰项不该因为 id/priority 被顺带注入
                for item in noise:
                    if item not in targets:
                        assert item not in result.text, f"无关记忆被注入：{item}"
            rate = hits / len(RECALL_CASES)
            print(f"\n[recall] 命中率 {hits}/{len(RECALL_CASES)} = {rate:.0%}")
            assert rate == 1.0
        finally:
            await db.close()

    asyncio.run(go())


def test_recall_never_injects_candidate() -> None:
    """候选记忆不注入：这是「待确认」这个状态唯一的意义。"""

    async def go() -> None:
        db, store = await _store_with([])
        try:
            await store.add(
                USER, scope="workspace", scope_id=WORKSPACE,
                content="测试用 pytest", category="convention", status=STATUS_CANDIDATE,
            )
            recaller = MemoryRecaller(store)
            result = await recaller.recall(USER, workspace_id=WORKSPACE, query="测试")
            assert result.injected == 0
            assert result.text == ""
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 3. 冲突


#: (旧记忆, 新记忆)：两条不能同时为真。
CONFLICT_PAIRS = [
    ("依赖用 npm 管理", "依赖改用 yarn 管理"),
    ("提交信息用中文", "提交信息用英文"),
    ("测试用 unittest", "测试一律用 pytest"),
    ("缩进用两个空格", "缩进一律用四个空格"),
    ("文档放在 wiki", "文档始终放在 docs 下"),
]


def test_conflict_resolution_accuracy() -> None:
    """矛盾对确认后必须只剩一条 active，旧的那条要留痕。"""

    async def go() -> None:
        db, store = await _store_with([])
        try:
            correct = 0
            for index, (old_text, new_text) in enumerate(CONFLICT_PAIRS):
                # 每对用独立用户：否则上一对留下的 active 会混进这一对的
                # 「只剩一条」统计里，断言就变成在数全局状态而不是这一对。
                user = f"{USER}-conflict-{index}"
                old = await store.add(
                    user, scope="user", scope_id="", content=old_text,
                    category="convention",
                )
                assert old is not None
                new = await store.add(
                    user,
                    scope="user",
                    scope_id="",
                    content=new_text,
                    category="convention",
                    status=STATUS_CANDIDATE,
                    contradicts_id=old,
                )
                assert new is not None
                assert await store.promote(user, new) is True

                active = await store.list(user, status=STATUS_ACTIVE)
                retired = await store.get(user, old)
                if (
                    len(active) == 1
                    and active[0]["id"] == new
                    and retired is not None
                    and retired["status"] == STATUS_SUPERSEDED
                ):
                    correct += 1

            rate = correct / len(CONFLICT_PAIRS)
            print(f"\n[conflict] 正确 {correct}/{len(CONFLICT_PAIRS)} = {rate:.0%}")
            assert rate == 1.0
        finally:
            await db.close()

    asyncio.run(go())


# ---------------------------------------------------------------- 4. 注入开销


def test_injection_stays_within_budget() -> None:
    """注入量必须收敛：50 条记忆也不能把第一段撑爆。

    这条同时是一个**成本指标**：注入字符数 ≈ 每轮固定支出的 token。
    它涨上去通常是有人把 `_MAX_LINE_CHARS` 调大或把预算改了。
    """

    async def go() -> None:
        # 内容必须各不相同：active 的部分唯一索引按 (user, scope, scope_id, content)
        # 去重，50 条相同文案只会插进去 1 条，测不出截断行为。
        contents = [f"偏好{index}：" + "细节" * 20 for index in range(50)]
        db, store = await _store_with(contents, scope="user")
        try:
            budget = 1200
            recaller = MemoryRecaller(store)
            result = await recaller.recall(USER, query="", budget_chars=budget)
            print(
                f"\n[budget] 注入 {result.injected} 条 / 省略 {result.omitted} 条"
                f" / 文本 {len(result.text)} 字符（预算 {budget}）"
            )
            assert result.injected > 0
            assert result.omitted > 0, "50 条记忆在 1200 字符预算下不可能全塞进去"
            # 每段严格受预算约束；超出的只有「另有 N 条未展示」这句提示
            assert len(result.text) <= budget + 200
        finally:
            await db.close()

    asyncio.run(go())


def test_total_budget_split_is_one_three_two() -> None:
    """用户只填一个总预算，内部按 1:3:2 拆（个人 < 项目，会话居中）。"""

    async def go() -> None:
        db, store = await _store_with([])
        try:
            recaller = MemoryRecaller(store)
            assert recaller._budgets(2400) == (400, 1200, 800)
            # 未配置（0/None）时退回环境变量/默认的三段值
            assert recaller._budgets(0) == recaller._budgets(None)
        finally:
            await db.close()

    asyncio.run(go())

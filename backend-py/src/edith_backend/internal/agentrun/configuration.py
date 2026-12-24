"""配置聚合：从各功能模块加载一次运行所需的配置。

对应 Go 版 internal/agentrun/configuration.go。
"""

from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..memory.recall import MODE_AUTO, MODE_OFF, memory_injection_enabled
from ..models.catalog import DEFAULT_MODEL_ID, Catalog, ModelDefinition
from ..sandbox.attachments import Attachment, AttachmentGrantError
from ..sandbox.attachments import registry as attachment_registry
from ..session.constraint_store import (
    ConstraintStore,
    constraint_budget_chars,
    constraints_enabled,
)
from ..skills.catalog import Catalog as SkillsCatalog
from ..skills.instruction import render_skill_instruction
from ..skills.types import Skill
from ..trace import PREPARE, Tracer
from ..userconfig.mcp_runtime import MCPRuntime
from ..userconfig.providers import Providers
from ..userconfig.settings import Settings
from ..workspace.memory_store import WorkspaceMemoryStore
from .types import Error, Request

logger = logging.getLogger(__name__)


# 与 Go 版保持一致的系统身份前缀
_BASE_IDENTITY = (
    "你是 EDITH AI Agent智能助手。请全程使用中文推理和回答，包括你的内部思考过程。\n"
    # 计划纪律：只说「先列计划」不够——必须同时说清「标完成要能被核对」，
    # 否则模型会把计划当成另一种更可信的自述（打勾比说话更像证据，但同样可能没做）。
    "多步任务（超过 3 步）先用 plan_update 建立计划，之后随进展更新；"
    "把某一项标为 done 时必须给出可核对的证据（改动的文件路径，或命令的退出码），"
    "没做成不要打勾。\n\n"
)


@dataclass
class ConfiguredRun:
    """已经可以交给执行层的完整运行输入。"""

    request: Request
    definition: ModelDefinition
    api_key: str
    system_instruction: str
    image_urls: list[str]
    message: str
    #: 本次 run 生效的记忆模式（auto / manual / off）。
    #: 抽取侧读它来决定「run 结束后要不要排队」——模式在 run 开始时确定，
    #: 而不是在收尾时再查一次库，避免同一轮里注入与抽取用了不同的设置。
    memory_mode: str = MODE_AUTO
    # mcp_tools: MCPToolContext | None = None


class RunConfigurations:
    """聚合模型、用户设置、供应商凭据、Skill 摘要、图片与上传文件。"""

    def __init__(
        self,
        models: Catalog,
        settings: Settings,
        providers: Providers,
        skills: SkillsCatalog | None = None,
        images=None,
        files=None,
        mcp: MCPRuntime | None = None,
        memories: WorkspaceMemoryStore | None = None,
        constraints: ConstraintStore | None = None,
        workspace_records=None,
        memory_recall=None,
    ) -> None:
        self.models = models
        self.settings = settings
        self.providers = providers
        self.skills = skills
        self.images = images
        self.files = files
        self.mcp = mcp
        self.memories = memories
        self.constraints = constraints
        # 工作区记录（目前只用来读 metadata.gitRemoteUrl）；为 None 时不注入绑定信息。
        self.workspace_records = workspace_records
        # 长期记忆召回（阶段 3）。为 None 时退回旧的 `load_injectable`
        # （工作区指令 + 旧表 kind='auto'），与 `traces=None` 同一种可选依赖风格：
        # 没有能力时不要假装有，也不要让调用方去猜。
        self.memory_recall = memory_recall

    async def _bound_remote(self, user_id: str, workspace_id: str) -> str:
        """取出工作区绑定的远端仓库，格式化成「owner/repo（host）」。

        读库失败或没绑定都返回空字符串——**静默跳过**：这只是提示信息，
        不该让一次 run 因为"查不到远端地址"而失败。
        """
        if self.workspace_records is None:
            return ""
        try:
            record = await self.workspace_records.get(user_id, workspace_id)
        except Exception as exc:  # noqa: BLE001 - 提示信息查询失败不影响执行
            logger.warning("read workspace record for prompt: %s", exc)
            return ""
        remote = str(((record or {}).get("metadata") or {}).get("gitRemoteUrl") or "").strip()
        return describe_remote(remote)

    async def load(self, request: Request, tracer: Tracer) -> ConfiguredRun | Error:
        # 每个阶段一个 prepare 子步骤：准备阶段曾经是整体黑盒，
        # 「点了发送半天没反应」时无法区分是这一步慢还是模型慢。
        # 1. 解析模型：请求未指定则用用户默认，再兜底平台默认
        async with tracer.step(PREPARE, "model.resolve") as model_step:
            # 优先级：请求显式指定 > 用户默认 > 平台默认。
            # 后两者是「可能失效的引用」——用户删掉自己加的自定义模型后，默认值会
            # 指向一个已不存在的 ID；显式指定则不做回退（用户选的就是它，报错更诚实）。
            explicit = bool(request.model_id)
            if not request.model_id:
                request.model_id = await self.settings.load_default_model_id(
                    request.user_id
                )
            if not request.model_id:
                request.model_id = DEFAULT_MODEL_ID

            definition = await self.models.find_for(request.user_id, request.model_id)
            if definition is None and not explicit and request.model_id != DEFAULT_MODEL_ID:
                request.model_id = DEFAULT_MODEL_ID
                definition = await self.models.find_for(
                    request.user_id, request.model_id
                )
            if definition is None:
                return Error("invalid_request", "unsupported modelId")

            # 2. 图片输入需模型支持视觉
            if request.image_ids and not definition.vision:
                return Error(
                    "invalid_request", "selected model does not support image input"
                )
            model_step.metadata["model"] = definition.id

        # 3. 加载供应商密钥
        try:
            async with tracer.step(PREPARE, "provider.api_key"):
                api_key = await self.providers.load_api_key(
                    request.user_id, definition.provider_id
                )
        except LookupError as exc:
            return Error("invalid_request", f"load model credential: {exc}")

        # 4. 加载人格提示词
        async with tracer.step(PREPARE, "settings.personality"):
            personality = await self.settings.load_personality(request.user_id)

        # 5. 校验上传文件（uploads/ 目录内已存在的普通文件）
        uploads: list[str] = []
        if request.upload_paths and self.files is not None:
            try:
                async with tracer.step(PREPARE, "uploads.validate"):
                    uploads = await self.files.validate_uploads(
                        request.user_id, request.session_id, request.upload_paths
                    )
            except Exception as exc:  # noqa: BLE001 - 文件校验失败统一转 invalid_request
                return Error("invalid_request", f"prepare uploaded files: {exc}")

        # 5.4 工作区文件（用户从文件面板点选，沙箱内已有，不复制、不登记）。
        #     和上传一样在模型开口之前校验：路径不对就立刻失败，而不是让模型
        #     先规划「我来读这个文件」再逐次撞墙。
        workspace_files: list[str] = []
        if request.workspace_paths and self.files is not None:
            try:
                async with tracer.step(PREPARE, "workspace_files.validate") as ws_step:
                    workspace_files = await self.files.validate_workspace_files(
                        request.user_id, request.session_id, request.workspace_paths
                    )
                    ws_step.metadata["count"] = len(workspace_files)
            except Exception as exc:  # noqa: BLE001 - 文件校验失败统一转 invalid_request
                return Error("invalid_request", f"prepare workspace files: {exc}")

        # 5.5 附件授权（只读引用，零拷贝）。
        #     在这里授权而不是等工具第一次读的时候：路径不可用时应该**在模型开口之前**
        #     失败。否则模型会先规划「我来读这个附件」，再逐次撞墙，浪费一整轮。
        #     授权按 (user, session, request) 绑定，run 收尾由 service 层 close 回收。
        attachments_granted: list[Attachment] = []
        if request.attachment_paths:
            async with tracer.step(PREPARE, "attachments.grant") as attach_step:
                try:
                    attachments_granted = attachment_registry.grant(
                        user_id=request.user_id,
                        session_id=request.session_id,
                        request_id=request.request_id,
                        paths=request.attachment_paths,
                    )
                except AttachmentGrantError as exc:
                    return Error("invalid_request", str(exc))
                # 只记数量与总字节：路径是用户本机绝对路径，不进 trace
                attach_step.metadata["granted"] = len(attachments_granted)
                attach_step.metadata["bytes"] = sum(
                    entry.size for entry in attachments_granted
                )

        # 6. 扫描 Skill 目录（单层，没有作用域可解析）
        skills: list[Skill] = []
        if self.skills is not None:
            async with tracer.step(PREPARE, "skills.summaries") as skills_step:
                scan = self.skills.scan()
                skills = scan.skills
                # 三件事都要落 trace：扫到几个、目录在不在、有没有坏掉的条目。
                # 只记「注入了几个」的话，「一个都没注进去」在 trace 里完全没有痕迹
                # ——那恰恰是最需要看 trace 的时刻。
                skills_step.metadata["count"] = len(skills)
                skills_step.metadata["status"] = "ok" if scan.exists else "missing"
                if scan.skipped:
                    skills_step.metadata["skipped"] = len(scan.skipped)
                    skills_step.metadata["skippedNames"] = ",".join(
                        name for name, _ in scan.skipped
                    )

        # 6.5 工作区指令（`project_memories.kind='user'`，等价 AGENTS.md）。
        #
        # 阶段 3 起自动记忆不再从这里读：新表 `memories` 已经接管，而阶段 1 把旧表
        # `kind='auto'` 原样保留着（迁移明确「不删不改源表」）。两边都读会把同一件事
        # 注入两遍——模型会以为是两条独立约定。
        #
        # `load_injectable` 保留给 `memory_recall is None` 的路径（测试与降级开关），
        # 行为与阶段 2 逐字节一致。
        workspace_memory = ""
        if request.workspace_id and self.memories is not None:
            async with tracer.step(PREPARE, "workspace.memory") as memory_step:
                if self.memory_recall is not None:
                    workspace_memory = await self.memories.load_instruction(
                        request.user_id, request.workspace_id
                    )
                    memory_step.metadata["source"] = "instruction"
                else:
                    workspace_memory = await self.memories.load_injectable(
                        request.user_id, request.workspace_id
                    )
                    memory_step.metadata["source"] = "legacy"
                memory_step.metadata["chars"] = len(workspace_memory)

        system_instruction = _BASE_IDENTITY + personality
        # 6.6 约束层：历史之外的一层，永不压缩。
        # 位置刻意靠前且独立成段——它和【项目背景】的性质不同：项目背景是「背景信息」，
        # 约束是「不许违反的边界」。混在一起写会让模型把硬约束当参考资料。
        if constraints_enabled() and self.constraints is not None:
            async with tracer.step(PREPARE, "constraints.inject") as constraint_step:
                constraint_block, injected, omitted = await self.constraints.render_for_prompt(
                    request.user_id,
                    session_id=request.session_id,
                    workspace_id=request.workspace_id,
                    budget_chars=constraint_budget_chars(),
                )
                constraint_step.metadata["injected"] = injected
                constraint_step.metadata["omitted"] = omitted
            if constraint_block:
                system_instruction += "\n\n" + constraint_block
            if omitted:
                # 绝不静默丢弃：预算截断必须可见，否则「约束没生效」无法归因。
                logger.warning(
                    "constraints_truncated user=%s session=%s injected=%d omitted=%d",
                    request.user_id,
                    request.session_id,
                    injected,
                    omitted,
                )

        # 6.7 长期记忆召回（阶段 3）。
        # 位置：约束之后、项目背景之前。约束是「不许做什么」，必须最靠前且措辞最硬；
        # 记忆是「应该知道什么」，属于背景信息，不该盖过约束的语气。
        #
        # 模式（阶段 5）：auto 抽 + 注、manual 只注、off 都不做。
        # 模式在**这里**读一次就定下来，随 `ConfiguredRun` 传给收尾的抽取逻辑，
        # 避免同一轮里「注入时是 off、抽取时又开了」这种自相矛盾。
        memory_block = ""
        memory_mode = MODE_AUTO
        memory_budget = 0
        if self.memory_recall is not None and self.settings is not None:
            async with tracer.step(PREPARE, "settings.memory") as memory_settings_step:
                memory_mode, memory_budget = await self.settings.load_memory(
                    request.user_id
                )
                memory_settings_step.metadata["mode"] = memory_mode
                memory_settings_step.metadata["budgetChars"] = memory_budget or "default"
        if (
            memory_injection_enabled()
            and self.memory_recall is not None
            and memory_mode != MODE_OFF
        ):
            async with tracer.step(PREPARE, "memory.recall") as recall_step:
                recalled = await self.memory_recall.recall(
                    request.user_id,
                    session_id=request.session_id,
                    workspace_id=request.workspace_id,
                    query=request.message,
                    # 0 = 未自定义，交给 recall 按环境变量/默认值处理
                    budget_chars=memory_budget or None,
                )
                recall_step.metadata["injected"] = recalled.injected
                recall_step.metadata["omitted"] = recalled.omitted
                recall_step.metadata["byScope"] = recalled.by_scope
                recall_step.metadata["byCategory"] = recalled.by_category
                if recalled.fallback:
                    # 项目级零命中、走了 priority 兜底。这个标记是回头调关键词表的
                    # 唯一依据：没有它，「这次为什么注入了一堆无关约定」无从解释。
                    recall_step.metadata["fallback"] = True
                memory_block = recalled.text

        if memory_block:
            system_instruction += "\n\n" + memory_block
        if workspace_memory:
            system_instruction += "\n\n【项目背景】\n" + workspace_memory
        # 6.7 注入渲染：唯一来源是上面扫出来的 skills。
        # 单独一个 trace step 是因为 `omitted` 必须同时出现在指令与 trace 里，
        # 缺任何一边都是「静默丢内容」。这里把这两个数一并交给调用方。
        async with tracer.step(PREPARE, "skills.inject") as inject_step:
            skills_render = render_skill_instruction(skills)
            instruction = append_uploads(skills_render.text, uploads)
            inject_step.metadata["injected"] = len(skills_render.injected)
            inject_step.metadata["budgetChars"] = skills_render.budget_chars
            if skills_render.omitted:
                inject_step.metadata["omitted"] = len(skills_render.omitted)
                # 名字一起记：只有数字时，"哪些被截了"要靠人重新算预算才知道
                inject_step.metadata["omittedNames"] = ",".join(skills_render.omitted)

        # 7. 把图片 ID 转为短期 URL
        image_urls: list[str] = []
        if request.image_ids and self.images is not None:
            try:
                async with tracer.step(PREPARE, "images.urls") as image_step:
                    image_urls = await self.images.message_image_urls(
                        request.user_id, request.session_id, request.image_ids
                    )
                    image_step.metadata["images"] = len(image_urls)
            except Exception as exc:  # noqa: BLE001 - 图片加载失败统一转 invalid_request
                return Error("invalid_request", f"load image input: {exc}")

        # 8. 拼装最终 system prompt
        # 本次修改：删除下方对 system_instruction 的重复整体赋值（曾覆盖掉第 6.5 步注入的
        # 【项目背景】/workspace_memory，属既有 bug），改为只追加 instruction 与工作区上下文。
        instruction = append_workspace_files(instruction, workspace_files)
        instruction = append_attachments(instruction, attachments_granted)
        if instruction:
            system_instruction += "\n\n" + instruction

        # 9. 注入当前会话工作区上下文（配合工具层自动补全，模型无需拼 workspace_id）
        # 本次新增：Web 场景模型无「当前目录」概念，显式告知其文件操作基座，减少误判。
        if request.workspace_id:
            system_instruction += (
                "\n\n【当前会话工作区】\n"
                f"当前会话关联工作区 ID：{request.workspace_id}。\n"
                "你的文件操作基于该工作区（Sandbox 内路径 workspace/{workspace_id}/...）。"
                "调用 Sandbox 文件工具时无需关心路径前缀，直接传相对路径"
                "（如 README.md、src/main.py）即可，工具会自动定位到该工作区。"
            )

            # 9.1 绑定的远端仓库：模型不必再去搜索、猜 owner/repo。
            # 未绑定或读不到时整段不追加——prompt 与改造前逐字节一致。
            bound_remote = await self._bound_remote(request.user_id, request.workspace_id)
            if bound_remote:
                system_instruction += (
                    "\n\n【绑定仓库】\n"
                    f"该工作区已绑定远端仓库：{bound_remote}。\n"
                    "需要远端操作（创建分支 / 推送 / 建 PR / 处理 Issue）时优先针对该仓库；"
                    "要操作其他仓库请先说明原因。"
                )

        # 8. 打开用户启用的 MCP 服务工具
        # mcp_tools: MCPToolContext | None = None
        # if self.mcp is not None:
        #     mcp_tools = await self.mcp.open_tools(request.user_id)

        return ConfiguredRun(
            request=request,
            definition=definition,
            api_key=api_key,
            system_instruction=system_instruction,
            image_urls=image_urls,
            message=message_with_attachments(
                message_with_workspace_files(
                    message_with_uploads(request.message, uploads), workspace_files
                ),
                attachments_granted,
            ),
            memory_mode=memory_mode,
            # mcp_tools=mcp_tools,
        )


def describe_remote(remote: str) -> str:
    """把远端 URL 压成「owner/repo（host）」，供系统提示使用。

    只取 hostname 与 path 前两段：URL 里若带了 `user:pass@`，**绝不会**出现在
    prompt 里——那等于把凭据写进模型上下文。
    """
    if not remote:
        return ""
    try:
        parsed = urlsplit(remote)
        host = parsed.hostname or ""
    except ValueError:
        return ""
    # 必须是带 scheme 的完整 URL：绑定接口只收 http(s)，这里再挡一次脏数据。
    if not parsed.scheme or not host:
        return ""
    path = parsed.path.strip("/")
    path = path.removesuffix(".git")
    repo = "/".join(part for part in path.split("/")[:2] if part)
    if host and repo:
        return f"{repo}（{host}）"
    return host or repo


def message_with_uploads(content: str, uploads: list[str]) -> str:
    """把附件名称写入用户消息，保证会话历史也能展示本次上传。"""
    content = content.strip()
    if not uploads:
        return content
    files = [f"- `{posixpath.basename(upload)}`" for upload in uploads]
    attachments = "附件：\n" + "\n".join(files)
    if not content:
        return attachments
    return content + "\n\n" + attachments


def append_uploads(instruction: str, uploads: list[str]) -> str:
    """把本次上传文件清单接在 Skill 段落之后（无附件时原样返回）。"""
    if not uploads:
        return instruction
    files = (
        "本次用户上传文件：\n- "
        + "\n- ".join(uploads)
        + "\n请通过 Sandbox 文件工具从 uploads/ 读取这些文件。"
    )
    if not instruction:
        return files
    return instruction + "\n\n" + files


def message_with_workspace_files(content: str, files: list[str]) -> str:
    """把「用户从工作区选的文件」写进用户消息（历史回放也要看得出带了哪些）。"""
    content = content.strip()
    if not files:
        return content
    lines = "\n".join(f"- `{path}`" for path in files)
    block = f"工作区文件：\n{lines}"
    return f"{content}\n\n{block}" if content else block


def append_workspace_files(instruction: str, files: list[str]) -> str:
    """告诉模型「用户已经明确选中这些工作区文件」。

    不写这一段的话，模型会自己去 `ls` 一遍工作区或猜路径——用户点选的动作
    就白做了。写路径而不是只写文件名：这些路径是沙箱内相对路径，模型可以原样
    传给文件工具。
    """
    if not files:
        return instruction
    block = (
        "【本次选中的工作区文件】\n"
        "用户从工作区目录树里明确选了以下文件，请优先读这些文件，不要另行猜测路径：\n"
        + "\n".join(f"- {path}" for path in files)
        + "\n以上是 Sandbox 内的相对路径，可直接传给文件工具。"
    )
    return f"{instruction}\n\n{block}" if instruction else block


def _human_size(size: int) -> str:
    value = float(max(size, 0))
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def append_attachments(instruction: str, attachments: list[Attachment]) -> str:
    """把「本次附件（只读引用）」清单接在指令末尾（无附件时原样返回）。

    这里必须写**绝对路径**：模型要拿这个字符串原样传给 `sandbox_read_file`。
    只写文件名会让它去 `uploads/` 里找一个根本不存在的副本（旧上传通道的坑）。
    """
    if not attachments:
        return instruction
    lines = "\n".join(
        f"- {entry.real_path}（{entry.name}，{_human_size(entry.size)}）"
        for entry in attachments
    )
    block = (
        "【本次附件（只读引用）】\n"
        "以下文件由用户本次显式选择，没有复制进沙箱；需要时用 sandbox_read_file "
        "传**绝对路径**读取。\n"
        f"{lines}\n"
        "它们只读：不要写回、不要 delete/move，也不要把它们当成工作区路径；"
        "要产出新文件请写到 workspace/ 下。"
    )
    return f"{instruction}\n\n{block}" if instruction else block


def message_with_attachments(content: str, attachments: list[Attachment]) -> str:
    """把附件路径写进用户消息（会话历史里也要能看出这一轮带了哪些文件）。"""
    content = content.strip()
    if not attachments:
        return content
    files = "\n".join(f"- `{entry.real_path}`" for entry in attachments)
    block = f"附件（只读引用）：\n{files}"
    return f"{content}\n\n{block}" if content else block

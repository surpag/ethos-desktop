"""sandbox 的 Agent 工具集：文件与进程操作。

对应 Go 版 internal/sandbox/tools.go + files.go + processes.go。
方案 B 用 OpenAI function calling 格式定义工具，execute 方法统一分发。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import shlex
from collections.abc import Awaitable, Callable

from ..gitops import (
    CloneUrlRejected,
    GitCommandRejected,
    plan_git_add,
    resolve_git_identity,
    run_git,
)
from .. import isolation
from ..permissions.paths import check_path, first_sensitive_entry
from ..permissions.types import PERMISSION_DENIED
from ..skills.budget import charge_skill_load
from ..skills.types import SKILL_FILE, SKILLS_PATH
from ..tools import COMMAND_ERROR, TOOL_FAILURE, command_stderr_hint, tool_error_result
from ..workspace.context import WorkspaceContext, WorkspaceUnavailableError
from . import job_guidance, job_logs
from . import jobs as job_registry
from .process_guard import reject_global_process_kill
from .attachments import Attachment, looks_absolute
from .attachments import registry as attachment_registry
from . import processes as process_registry
from .local import EditMatchError, LocalSandbox, SandboxPathError
from .service import Service
from .types import FileType
from .workspace import ALLOWED_BASE_DIRS, WORKSPACE, relative_path, workspace_path

logger = logging.getLogger(__name__)

DEFAULT_READ_LINES = 200  # read_file 默认读取行数（按行，替换原 32KB 字节截断）
#: 默认超时。Windows + ASRT 每条命令都要重新启动隔离层（实测 68–150s 级），
#: 这不是命令慢而是环境成本；`local.py` 会单独叠加启动宽限，这里的 timeoutMs
#: 只约束命令本身。默认 3 分钟用于真正卡死时兜底，模型可用 timeoutMs 覆盖（上限 30 分钟）。
DEFAULT_COMMAND_TIMEOUT_MS = 180_000
#: 超时下限。模型会凭直觉传 20-30s（"一条 echo 而已"）；启动宽限已由 `local.py`
#: 单独叠加，下限保护的是命令本身的预算，并在发生钳制时回报实际用值。
MIN_COMMAND_TIMEOUT_MS = 90_000
#: 命令超时硬上限（30 分钟）。旧实现允许模型传任意 `timeoutMs`，等于给了一条
#: "把一轮工具调用卡住一小时"的路径；30 分钟足够跑完整构建与测试。
MAX_COMMAND_TIMEOUT_MS = 30 * 60 * 1000
MAX_COMMAND_OUTPUT = 32 * 1024
#: A/B 实验开关（仅实验用）：`ETHOS_SHELL_BATCH_HINT=0` 时去掉 run_shell 的
#: “合并小检查/批量验证”引导，作为对照组；默认开启。
SHELL_BATCH_HINT_ENV = "ETHOS_SHELL_BATCH_HINT"
SHELL_BATCH_HINT_TEXT = (
    "隔离会话会在同一策略下复用，但每次 shell 调用仍有往返与输出截断成本："
    "多个只读检查/探测可以合并成一条命令（`&&`、`;` 或一个脚本）；"
    "重复的“改一点→构建→截图”验证可合并成一次批处理；合并验证不等于跳过验证。"
)


def _shell_batch_hint() -> str:
    if os.getenv(SHELL_BATCH_HINT_ENV, "1").strip().lower() in {"0", "false", "off", "no"}:
        return ""
    return SHELL_BATCH_HINT_TEXT
#: `shell_job(action="wait")` 的上限。再长就该靠完成事件（PR4）而不是占着工具调用；
#: 单次等待超过 30s 时模型自己也说不清"到底等了什么"。
MAX_JOB_WAIT_MS = 30_000
#: 等待轮询间隔。服务端睡眠不消耗模型轮次，0.2s 足够让"1 秒的构建"立刻返回。
JOB_POLL_INTERVAL_S = 0.2


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def _guide(action: str) -> str:
    return action + "\n\n" + WORKSPACE.tool_guide()


def _missing_command_error() -> dict:
    """空 `command` 的统一拒绝：三个进程入口同一形状，不走 ValueError 兜底。

    抛 `ValueError` 会被 `tool_error_result` 套上"沙箱路径必须以 skills/..."的通用
    建议，与真正的原因（没写 command）对不上；模型会按路径建议改一个根本无关的参数。
    """
    return {
        "error": "command is required",
        "kind": COMMAND_ERROR,
        "retryable": True,
        "suggestion": "command 写程序名（如 npm），参数放进 args 数组。",
    }


def _join_argv(command: str, argv: list[str] | None) -> str:
    """把程序名与参数数组合并成完整命令行。

    沙箱的命令接口只接收完整命令字符串（没有独立的 `args` 参数），
    因此当模型把参数拆进 `args` 数组时，需在此合并；`argv` 为空时原样返回 command
    （此时模型通常已把完整命令写在 command 里）。
    """
    if not argv:
        return command
    return " ".join([command, *(shlex.quote(str(a)) for a in argv)])


def _parse_command_timeout_ms(args: dict) -> tuple[int, dict | None]:
    """解析并校验 `timeoutMs`，前台两个入口共用同一份实现。

    返回 `(requested_ms, error_response)`：校验通过时 `requested_ms` 是模型请求的
    超时（尚未钳制），`error_response` 为 `None`；非法时 `error_response` 是可以
    直接返回给模型的结构化 `command_error`，调用方必须立即返回它。

    不用 `args.get("timeoutMs") or DEFAULT_COMMAND_TIMEOUT_MS` 兜底：`0` 是 falsy，
    会被静默替换成默认值；非整数在 `< 1` 比较时抛 `TypeError`，被工具层归成
    `retryable=False` 的系统故障并计入熔断。模型明确写的非法值必须让它看见。
    """
    raw = args.get("timeoutMs")
    if raw is None:
        return DEFAULT_COMMAND_TIMEOUT_MS, None
    try:
        timeout = int(raw)
    except (TypeError, ValueError):
        timeout = 0
    if timeout < 1:
        return 0, {
            "error": "timeoutMs must be positive",
            "kind": COMMAND_ERROR,
            "retryable": True,
            "suggestion": f"省略则默认 {DEFAULT_COMMAND_TIMEOUT_MS}ms，上限 {MAX_COMMAND_TIMEOUT_MS}ms。",
        }
    return timeout, None


def _parse_wait_ms(args: dict) -> tuple[int, dict | None]:
    """解析并校验 `shell_job(wait)` 的 `waitMs`，与 `timeoutMs` 同一口径。

    省略或 0 = 不等待（立即返回当前状态）；非整数 / 负数 → 结构化 `command_error`，
    不进入等待；超过上限由调用方钳制并回报 `waitClampedToMs`。
    """
    raw = args.get("waitMs")
    if raw is None:
        raw = args.get("wait_ms")
    if raw is None:
        return 0, None
    try:
        wait_ms = int(raw)
    except (TypeError, ValueError):
        wait_ms = -1
    if wait_ms < 0:
        return 0, {
            "error": "waitMs must be a non-negative integer",
            "kind": COMMAND_ERROR,
            "retryable": True,
            "suggestion": f"省略或 0 立即返回当前状态；上限 {MAX_JOB_WAIT_MS}ms。",
        }
    return wait_ms, None


def _command_cwd(workspace_id: str) -> str:
    """进程类工具的初始 cwd：有工作区就是工作区根，没有就是 `work/`。

    返回的是**虚拟路径**，由 `LocalSandbox.resolve()` 落地（未绑定态
    `workspace-volumes/{id}` 按需创建、绑定态用户目录）。这里不能自己拼真实
    路径：绑定判定只有一处，散到第二个地方就必然出现"文件工具写 A、shell 读 B"。

    为什么不固定 `work/`：绑定态下文件工具落在用户目录，而 `work/` 在沙箱树里，
    shell 里 `ls`/`cat` 看到的是 `workspace-volumes` 那份旧副本。同一轮里两个视图，
    模型会把同一个路径重试到熔断（S4 之前就是这个状态）。
    """
    if workspace_id:
        return WORKSPACE.workspace_path(workspace_id)
    return WORKSPACE.work_path()


def _reject_git_program(command: str) -> dict | None:
    """git 统一走 git 工具。返回拒绝结果，未命中返回 None。

    诚实边界（不要当成安全护栏写进注释以外的地方）：这只是"引导 + 纵深防御"，
    `bash -c "git push"` 仍能绕过；真正的边界是沙箱内不注入凭据。
    """
    program = command.split()[0] if command.split() else ""
    if program and program.rstrip("/").rsplit("/", 1)[-1] in ("git", "git.exe"):
        return {
            "error": "git 请使用 git 工具（受命令白名单 / SSRF / 输出脱敏约束），不要用 shell 直接执行。",
            "kind": COMMAND_ERROR,
            "retryable": True,
            "suggestion": "改用 git 工具，subcommand 可取 status / log / diff / clone 等只读子命令。",
        }
    return None


def _command_cwd_for(raw: object, workspace_id: str) -> tuple[str, str]:
    """解析 `run_shell` 的 cwd，返回 `(虚拟路径, 错误说明)`。

    只接受两种写法，其余一律拒绝：
    1. 空 / `.` → 工作区根（与 `sandbox_run_command` 完全一致）；
    2. `workspace/{id}/...`（或 `/home/user/...`）内的路径 —— 相对写法按工作区根解析。

    **为什么必须挡住 `..`**：cwd 决定命令的落点，而 shell 不受文件类工具的
    路径白名单约束。放任 `cwd=../../..` 等于让一个"方便参数"变成越界入口；
    这里做一次归一化检查，隔离层再兜底一次。
    """
    base = _command_cwd(workspace_id)
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == ".":
        return base, ""
    if text.startswith("/"):
        normalized = posixpath.normpath(text)
        if normalized != WORKSPACE.root and not normalized.startswith(WORKSPACE.root + "/"):
            return "", f"cwd 越出沙箱根 {WORKSPACE.root}: {raw}"
        return normalized, ""
    if ":" in text.split("/")[0]:
        return "", f"cwd 必须是工作区内的相对路径或 /home/user/... 形式: {raw}"
    joined = posixpath.normpath(posixpath.join(base, text))
    base_norm = posixpath.normpath(base)
    if joined != base_norm and not joined.startswith(base_norm.rstrip("/") + "/"):
        return "", f"cwd 不能上溯到工作区之外: {raw}"
    return joined, ""


# 需要做工作区路径补全的文件类工具（进程类工具只改 cwd，路径仍按虚拟名称原样传）
# 本次新增：配合 workspace_id 的「隐式工作区」能力（Web 场景模型无当前目录概念）
_FILE_TOOLS = {
    "sandbox_list_files", "sandbox_read_file", "sandbox_grep",
    "sandbox_write_file", "sandbox_edit_file",
    "sandbox_make_directory", "sandbox_move_path", "sandbox_delete_path",
}

# 需要把「当前工作区」传给 `_op_*` 的工具。分两类理由，但都指向同一件事：
# 执行层必须知道这次执行落在哪个工作区，而不是自己猜。
# - 文件类：`workspace_path` 用它判定越权、补全缺省的 ID 段；
# - 进程类：cwd 要落在工作区根（S4）。漏了这一条，shell 仍以 `work/` 起进程，
#   与文件工具看两个目录——「刚写完就 cat 不到」正是这么回来的。
_WORKSPACE_SCOPED_TOOLS = _FILE_TOOLS | {
    "sandbox_run_command",
    "sandbox_start_process",
    "run_shell",
}

# 方案 B（B2/B3）：可能改变沙箱文件内容的工具 → 触发本地↔沙箱增量同步
_MUTATING_TOOLS = {
    "sandbox_write_file", "sandbox_edit_file", "sandbox_run_command", "run_shell",
    "sandbox_make_directory", "sandbox_move_path", "sandbox_delete_path",
}

# 各文件类工具需要做「工作区授权校验」的路径字段。
# 新增文件类工具时必须同步登记（tests/test_stage10.py 有断言，漏登记会测试失败而不是静默放行）。
_PATH_FIELDS: dict[str, tuple[str, ...]] = {
    "sandbox_list_files": ("path",),
    "sandbox_read_file": ("path",),
    "sandbox_grep": ("path",),
    "sandbox_write_file": ("path",),
    "sandbox_edit_file": ("path",),
    "sandbox_make_directory": ("path",),
    "sandbox_delete_path": ("path",),
    "sandbox_move_path": ("from", "to"),
}

# 审计摘要要跳过的"大字段"（文件内容），避免把正文写进日志。
# `old_string` / `new_string` 同样是正文片段：局部编辑的定位串动辄上百行，
# 原样写进日志既撑爆审计表，也把代码内容散到了日志里。
_BULKY_ARG_KEYS = {"content", "data", "old_string", "new_string"}

def skill_body_key(raw: object) -> str:
    """若该路径是**某个 Skill 的正文**（`skills/{dir}/SKILL.md`），返回 Skill 目录键。

    只认这一种形状：`scripts/` 与 `references/` 是按需片段，把整个目录都计入
    会把正常使用误伤（读一个 30KB 的 references 就撞掉一半额度）。

    键用**目录名**而不是 frontmatter 里的 name：两者可以不同，而磁盘路径永远是
    目录名——按 name 记账会让同一份正文被算成两个 Skill。
    """
    if not isinstance(raw, str):
        return ""
    path = raw.replace("\\", "/").strip("/")
    # 模型传绝对路径（`/home/user/skills/...`）和相对路径都合法，统一成相对形式。
    if path.startswith("home/user/"):
        path = path[len("home/user/") :]
    if not path.endswith("/" + SKILL_FILE):
        return ""
    parent = path[: -len(SKILL_FILE) - 1]  # 去掉 `/SKILL.md`
    if parent.startswith(SKILLS_PATH + "/") and "/" not in parent[len(SKILLS_PATH) + 1 :]:
        return parent
    return ""


def _complete_workspace_path(path: str, workspace_id: str) -> str:
    """把模型传入的路径补全成带白名单顶级目录的形式。

    - 空 / '.' → 工作区根（无工作区时是 `work/`）
    - 显式顶层目录（uploads/ work/ artifacts/ skills/ workspace/）→ 原样
    - 其余 → 视为相对路径，自动补前缀

    没有绑定工作区时补 `work/`，**不再原样透传**：透传会让模型最自然的
    `app.py` 撞上顶级目录白名单（写不进任何文件），而同一个 run 里 shell 的
    `cat app.py` 却是成功的——两个视图，模型只会把同一个路径重试到熔断。
    `work/` 正是 `_command_cwd` 在无工作区时给 shell 的 cwd，两边因此一致。
    """
    relative = (path or "").strip().replace("\\", "/")
    if not workspace_id:
        if not relative or relative == ".":
            # 空路径保持为空：`allow_root=False` 的工具（写/删/move）会据此拒绝，
            # 这是防误删整棵 work/ 的老护栏，不能因为补全而失效。
            return relative
        if relative.startswith("/") or (len(relative) > 1 and relative[1] == ":"):
            # 绝对路径交给 `workspace_path` 报「必须相对」的准确错误，不在这层改写
            return relative
        if relative.split("/")[0] in ALLOWED_BASE_DIRS:
            return relative
        return f"{WORKSPACE.work}/{relative}"
    if not relative or relative == ".":
        return f"workspace/{workspace_id}"
    if relative.split("/")[0] in ALLOWED_BASE_DIRS:
        return relative
    return f"workspace/{workspace_id}/{relative}"


def _scope_violation(name: str, args: dict, workspace_id: str) -> str:
    """检查补全后的路径是否越出当前工作区。

    返回越权原因（可读、供模型自救），未越权返回空串。
    这是唯一的授权卡点：所有文件类工具、所有路径字段都经此校验，
    新增工具只要登记到 _PATH_FIELDS 就自动受约束。
    """
    for key in _PATH_FIELDS.get(name, ()):
        value = args.get(key)
        if value is None:
            continue
        try:
            workspace_path(value, allow_root=True, current_workspace_id=workspace_id)
        except PermissionError as exc:
            return str(exc)
        except ValueError:
            # 绝对路径 / '..' 等格式问题由各 _op_* 内部校验并转成工具错误，此处不重复报
            continue
    return ""


# 敏感路径段：Agent 不应读写/删除。.git 是 git 能力根基（删了 git 工具就废），
# .env / SSH 私钥 / 凭据文件是真实密钥——任何文件类工具都不该碰。
#
# 规则本体在 `permissions/paths.py`（那里是唯一权威源，包含 Windows/Unix 分隔符、
# 大小写、`..` 穿越与符号链接的处理）。这里只负责「哪些参数是路径」这一层认知。
def _sensitive_path_violation(name: str, args: dict) -> str:
    """检查文件类工具的**逻辑**路径是否命中敏感段。

    返回命中的敏感描述（供模型自救），未命中返回空串。这是第一遍：
    第二遍（宿主真实路径）见 `_sensitive_real_violation`。
    """
    for key in _PATH_FIELDS.get(name, ()):
        value = args.get(key)
        if not value:
            continue
        hit = check_path(value)
        if hit:
            return hit
    return ""


def _sensitive_real_violation(
    sandbox: LocalSandbox, name: str, args: dict, workspace_id: str
) -> str:
    """第二遍：把逻辑路径解析成宿主真实路径再判一次（堵符号链接绕过）。

    逻辑路径可以完全干净，落点却是 `C:\\Users\\me\\.ssh\\id_rsa`：
    `sandbox_run_command ln -s ~/.ssh work/k` 在 `full` 档是允许的，之后
    `sandbox_read_file work/k/config` 看上去毫无问题。只有看真实路径才拦得住。

    解析失败一律拒绝：「说不清它指向哪」不能当成「没问题」。
    """
    for key in _PATH_FIELDS.get(name, ()):
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            virtual = workspace_path(
                value, allow_root=True, current_workspace_id=workspace_id
            )
            real = os.path.realpath(sandbox.resolve(virtual))
        except WorkspaceUnavailableError:
            # 绑定目录不可用**不是**「路径可疑」。在这里把它翻成敏感路径，用户收到的
            # 建议会是「改操作其他文件」——方向完全错。交给执行层的 fail-closed 报准确原因。
            raise
        except SandboxPathError:
            # 解析到沙箱根之外 = 落点不可控。可能与符号链接无关（路径本身越界），
            # 但两种情况下我们都不能说「它没问题」——按不可判定拒绝。
            return "路径解析后越出沙箱根（疑似符号链接指向外部）"
        except (PermissionError, ValueError):
            # 越权 / 格式问题由授权层与各 _op_* 报，不在这里抢错误语义
            continue
        except Exception:  # noqa: BLE001 - 无法解析真实落点 = 无法判定
            return "路径无法解析为真实位置"
        hit = check_path(real)
        if hit:
            return hit
    return ""


def _sensitive_git_violation(arguments: dict) -> str:
    """`git add` 的显式路径也要过敏感检查。

    为什么单独处理：`git add .env && git commit && git_push` 是一条完整的
    密钥外送链路——文件内容会被写进提交并推到远端，而这条链路上每一步都是
    「合法工具 + 合法参数」。`add` 是 git 白名单里唯一接收路径参数的子命令
    （`clone` 收的是 URL），所以只需覆盖它。
    """
    if str(arguments.get("subcommand") or "").strip() != "add":
        return ""
    raw_args = arguments.get("args")
    if not isinstance(raw_args, list):
        return ""
    for arg in raw_args:
        hit = check_path(str(arg))
        if hit:
            return hit
    return ""


def _sensitive_refusal(
    error: str, suggestion: str, *, reason: str = "sensitive_path"
) -> dict:
    """敏感路径拒绝的统一出口（三个入口共用同一个 shape）。

    `kind` 是 `permission_denied` 而不是 `command_error`：命中敏感段时换哪个工具、
    换哪个档位都成功不了，是**确定性**拒绝。写成业务错误的话，模型会按
    「换个路径再试」处理，而这条路径永远试不过；被拒的写入还会被当成
    「已产生变更」污染完成证据。

    `reason` 用来区分「确实命中」与「无法核对所以不放行」：两者都是 fail-closed，
    但前者是「换个路径」，后者是「换个问法」。
    """
    return {
        "error": error,
        "kind": PERMISSION_DENIED,
        "retryable": False,
        "reason": reason,
        "suggestion": suggestion,
    }


async def _sensitive_subtree_violation(
    sandbox: LocalSandbox, name: str, args: dict, workspace_id: str
) -> str:
    """第三遍：容器操作要**按条目**判，目标路径干净不代表里面干净。

    `sandbox_delete_path work/archive` 的路径串里一个敏感段都没有，但
    `files.remove` 对目录是递归删除的——真正被删掉的是目录里的每一条。
    只判目标路径等于只看信封。

    只用在会产生「整棵树」效果的入口（当前是 `sandbox_delete_path`）。
    `git add` 同样需要按条目判，但它的问法不同（要问 git 而不是问文件系统，
    否则 `.gitignore` 会让结果不准），见 `gitops.plan_git_add`。
    """
    for key in _PATH_FIELDS.get(name, ()):
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            virtual = workspace_path(
                value, allow_root=True, current_workspace_id=workspace_id
            )
            real = os.path.realpath(sandbox.resolve(virtual))
        except WorkspaceUnavailableError:
            # 同 `_sensitive_real_violation`：不可用不是「路径可疑」，别抢错误语义。
            raise
        except SandboxPathError:
            # 越界在 `_sensitive_real_violation` 已经拒过；这里不抢错误语义
            continue
        except (PermissionError, ValueError):
            continue
        except Exception:  # noqa: BLE001 - 无法解析真实落点 = 无法判定
            return "路径无法解析为真实位置"
        try:
            hit = first_sensitive_entry(real)
        except OSError as exc:
            # 读不到目录就不能说「里面没问题」
            return f"目录内条目无法核对（{exc.__class__.__name__}）"
        if hit:
            return f"目录内条目 {hit}"
    return ""


MAX_EDITS_PER_CALL = 50


def _edit_batch(arguments: dict) -> list[dict] | None:
    """解析 `edits` 批量参数；返回 `None` 表示走单条路径。

    互斥是硬要求：两种写法同时出现时，谁覆盖谁都是猜的，而这里"猜"的后果
    是改错位置。宁可直接拒绝并要求模型二选一。
    """
    raw = arguments.get("edits")
    if raw is None:
        return None
    if arguments.get("old_string") is not None or arguments.get("new_string") is not None:
        raise ValueError("edits 与 old_string/new_string 不能同时传：二选一")
    if not isinstance(raw, list):
        raise ValueError("edits 必须是数组")
    if not raw:
        raise ValueError("edits 不能为空数组；单处修改请直接用 old_string/new_string")
    if len(raw) > MAX_EDITS_PER_CALL:
        raise ValueError(
            f"单次最多 {MAX_EDITS_PER_CALL} 个改动块（收到 {len(raw)} 个）。"
            "请拆成多次调用，每次的失败面更小"
        )
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"edits[{index}] 必须是 {{old_string, new_string}} 对象")
        missing = [k for k in ("old_string", "new_string") if k not in item]
        if missing:
            raise ValueError(f"edits[{index}] 缺少字段：{', '.join(missing)}")
    return raw


def _audit_digest(args: dict, limit: int = 300) -> str:
    """审计摘要：跳过文件内容等大字段，只保留结构与关键参数（避免日志被正文撑爆）。"""
    if not isinstance(args, dict):
        return repr(args)[:limit]
    parts = []
    for key, value in args.items():
        if key in _BULKY_ARG_KEYS:
            parts.append(f"{key}=<{len(str(value))} chars>")
        else:
            parts.append(f"{key}={value}")
    text = " ".join(parts)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…(len={len(text)})"


async def _list_dir_names(sandbox: LocalSandbox, directory: str) -> list[str]:
    """列出目录下的条目名（仅用于错误提示）；目录不存在或失败时静默返回空列表。"""
    try:
        entries = await sandbox.files.list(directory)
        return [e.name for e in entries]
    except Exception:  # noqa: BLE001 - 仅用于增强错误提示，失败不阻塞
        return []


def _workspace_root_of(path: str) -> str:
    """从工作区绝对路径推断 workspace/{id} 边界（空目录回收不得越界）。"""
    parts = path.split("/")
    try:
        idx = parts.index(WORKSPACE.workspace)
    except ValueError:
        return ""
    if len(parts) < idx + 2:
        return ""
    return "/".join(parts[: idx + 2])


async def _prune_empty_parents(sandbox: LocalSandbox, file_path: str) -> list[str]:
    """删除文件/目录后回收空父目录，上溯到 workspace/{id} 根为止。

    为什么需要：`sandbox_delete_path mp/agent-learn` 只会删掉子目录，父目录 `mp`
    留成空壳，文件列表里这个名字还在 —— 用户与 Agent 都容易误判为「没删掉」。

    安全性：`files.remove` 对目录是**递归删除**的，所以必须先 list 确认为空
    才能删；否则会把父目录下其它未参与本次删除的文件一起删掉。
    """
    root = _workspace_root_of(file_path)
    if not root:
        return []
    reclaimed: list[str] = []
    current = posixpath.dirname(file_path)
    while current.startswith(root + "/"):
        try:
            remaining = await sandbox.files.list(current, depth=1)
        except Exception:  # noqa: BLE001 - 目录不存在：停止上溯
            break
        if remaining:
            break
        try:
            await sandbox.files.remove(current)
        except Exception:  # noqa: BLE001 - 并发写入 / 已不存在
            break
        reclaimed.append(relative_path(current))
        current = posixpath.dirname(current)
    return reclaimed


_LARGE_FILE_BYTES = 512 * 1024  # 超过此大小改用 sed 按行读，避免全量传输


async def _read_file_slice(
    sandbox: LocalSandbox, file_path: str, start_line: int, limit: int
) -> tuple[list[str], int, int]:
    """读取文件指定行区间，返回 (选中行, 总行数, 结束行)。

    小文件直读后切片（简单可靠）；大文件用 sed 按行读 + wc -l 数行，避免全量传输。
    """
    try:
        size = (await sandbox.files.get_info(file_path)).size or 0
    except Exception:  # noqa: BLE001 - 取不到大小则回退直读（read 会再抛 FileNotFoundError）
        size = 0

    # `supports_large_read` 是后端的能力声明（见 sandbox/local.py）：本地沙箱读磁盘
    # 没有网络成本，不需要"大文件改用 sed 按行读"这条优化。而那个分支依赖
    # `sed` / `wc`，Windows 上没有这两个可执行文件——一旦文件超过 512KB 就会整条失败。
    if size <= _LARGE_FILE_BYTES or getattr(sandbox, "supports_large_read", False):
        data = await sandbox.files.read(file_path)
        all_lines = data.splitlines()
        total = len(all_lines)
        if start_line > total:
            return [], total, total
        end = min(start_line + limit - 1, total)
        return all_lines[start_line - 1 : end], total, end

    quoted = shlex.quote(file_path)
    # 内部探测命令同样要有超时上限：不传 timeout 等于 `wait_for(..., None)`，一旦卡住
    # 就会占着这次工具调用直到外层放弃（ASRT 启动宽限由 local.py 另行叠加）。
    wc = await sandbox.commands.run(f"wc -l < {quoted}", timeout=30.0)
    total = int((wc.stdout or "0").strip() or "0")
    if start_line > total:
        return [], total, total
    end = min(start_line + limit - 1, total)
    sed = await sandbox.commands.run(f"sed -n '{start_line},{end}p' {quoted}", timeout=30.0)
    return (sed.stdout or "").splitlines(), total, end


class SandboxToolSet:
    """Sandbox 自己提供的文件与进程工具集合。"""

    def __init__(
        self,
        service: Service,
        git_identity_provider: Callable[[str], Awaitable[tuple[str, str]]] | None = None,
        push_workspace: Callable[[str, str, str, str, str], Awaitable[dict]] | None = None,
        remote_info: Callable[[str, str], Awaitable[dict]] | None = None,
    ) -> None:
        self._service = service
        # 解析用户的 git 提交身份（user_id → (name, email)）；未注入或失败时用平台默认
        self._git_identity_provider = git_identity_provider
        # 推送能力由组合根注入（签名：user_id, session_id, workspace_id, branch,
        # remote_branch -> 结果）。
        # 用可调用对象注入而不是 import gitops.orchestrator：后者依赖 sandbox.service，
        # 直接 import 会形成 sandbox ↔ gitops 循环。推送实现只有一份（gitops.push/orchestrator），
        # 本工具是它的 Agent 入口。
        self._push_workspace = push_workspace
        # 只读：远端分支列表 + 默认分支。让模型推送前能看清远端真相，
        # 而不是凭「本地分支叫什么」猜目标分支（真实事故）。
        self._remote_info = remote_info

    async def prewarm(
        self,
        *,
        user_id: str,
        session_id: str,
        workspace_id: str = "",
        context=None,
    ) -> None:
        """run 开始时的沙箱会话预热入口（由 ToolRegistry 转发，best-effort）。"""
        await self._service.prewarm(user_id, session_id, context=context)

    async def _resolve_git_identity(self, user_id: str) -> tuple[str, str]:
        """解析提交身份：用户设置优先，失败回退平台默认（不阻塞 git 调用）。"""
        if self._git_identity_provider is None or not user_id:
            return resolve_git_identity()
        try:
            return await self._git_identity_provider(user_id)
        except Exception as exc:  # noqa: BLE001 - 身份解析失败不阻塞 git
            logger.warning("resolve git identity failed user=%s: %s", user_id, exc)
            return resolve_git_identity()

    def tool_definitions(self) -> list[dict]:
        return [
            _tool("sandbox_list_files", _guide("列出当前会话 Sandbox 工作区中的文件和目录。"),
                  {"path": {"type": "string", "description": "Workspace-relative directory"},
                   "depth": {"type": "integer", "description": "Directory depth; default 1"}}, []),
            _tool("sandbox_read_file", _guide(
                      "读取当前会话 Sandbox 工作区中的文本文件。"
                      "用户本次消息里附带的本地文件也可以读：它们以绝对路径出现在"
                      "「本次附件（只读引用）」清单里，**只能读、不能改**，也不在任何"
                      "工作区目录内（不要对它们用 write/delete/move）。"),
                  {"path": {"type": "string", "description": "Workspace-relative text file；或本次附件清单里的绝对路径（只读）"},
                   "offset": {"type": "integer", "description": "起始行号（1-based，默认 1）"},
                   "limit": {"type": "integer", "description": "读取行数（默认 200 行）"}}, ["path"]),
            _tool("sandbox_grep", _guide(
                      "在工作区文件里按**内容**定位，返回命中的文件路径、行号和那一行文本。"
                      "要回答「这个符号/配置定义在哪」「哪几处引用了它」时用它。"
                      "**不要用 run_shell 跑 grep**：那要额外付一次 shell 启动与隔离初始化，"
                      "而这条调用是毫秒级，结果还可复用。"
                      "默认跳过 node_modules/.git/dist 等目录，跳过二进制与大文件，"
                      "单次最多返回 200 条。拿到行号后用 sandbox_read_file 取上下文，"
                      "再用 sandbox_edit_file 改。"
                      "pattern 按正则（Python 语法）解析；要搜含 `.` `*` `(` 的字面串时传 literal=true。"),
                  {"path": {"type": "string",
                            "description": "搜索起点：目录（如 src）或单个文件"},
                   "pattern": {"type": "string",
                               "description": "正则表达式；literal=true 时按纯字符串匹配"},
                   "glob": {"type": "string",
                            "description": "文件名过滤，如 *.js、*.css（默认不限）"},
                   "ignore_case": {"type": "boolean", "description": "忽略大小写（默认 false）"},
                   "literal": {"type": "boolean",
                               "description": "true = 不做正则解析，按字面量匹配"},
                   "max_matches": {"type": "integer",
                                   "description": "最多返回多少条命中，默认 200（上限 200）"}},
                  ["path", "pattern"]),
            _tool("sandbox_write_file", _guide(
                      "在当前会话 Sandbox 中创建或覆盖文本文件。"
                      "**改已有文件的某几行请用 sandbox_edit_file**：整篇覆盖要重新输出"
                      "整个文件，大文件上既慢又挤占上下文。"),
                  {"path": {"type": "string", "description": "Workspace-relative file"},
                   "content": {"type": "string", "description": "Text content"}}, ["path", "content"]),
            _tool("sandbox_edit_file", _guide(
                      "局部编辑。两种用法**二选一**："
                      "① 单处修改：传 old_string + new_string；"
                      "② 同一文件多处修改：传 edits 数组（顺序应用，全部成功才落盘，"
                      "任一处定位失败则整次不改，并返回 editIndex 指明第几个）。"
                      "old_string 默认必须能**唯一**定位：匹配到多处返回 MULTIPLE_MATCHES"
                      "（需带上前后各一行再试），一处都没有返回 OLD_STRING_NOT_FOUND"
                      "（需先 sandbox_read_file 读回原文）。创建文件或整篇重写用 "
                      "sandbox_write_file。"
                      "**不要用 run_shell 里的 sed / python -c 做局部修改**："
                      "每条命令都要额外付一次 shell 启动与隔离初始化。"),
                  {"path": {"type": "string", "description": "Workspace-relative text file"},
                   "old_string": {"type": "string",
                                  "description": "要被替换的原文片段，按 sandbox_read_file 读到的原样提交"},
                   "new_string": {"type": "string", "description": "替换后的片段"},
                   "replace_all": {"type": "boolean",
                                   "description": "true = 替换全部匹配（默认 false，要求唯一匹配）"},
                   "edits": {"type": "array",
                             "description": "多处修改时用它（与 old_string/new_string 互斥）",
                             "items": {"type": "object",
                                       "properties": {
                                           "old_string": {"type": "string"},
                                           "new_string": {"type": "string"},
                                           "replace_all": {"type": "boolean"}},
                                       "required": ["old_string", "new_string"]}}},
                  ["path"]),
            _tool("sandbox_make_directory", _guide("创建目录，包括缺失的父目录。"),
                  {"path": {"type": "string", "description": "Workspace-relative path"}}, ["path"]),
            _tool("sandbox_move_path", _guide("移动或重命名当前会话 Sandbox 中的文件或目录。"),
                  {"from": {"type": "string", "description": "Source path"},
                   "to": {"type": "string", "description": "Destination path"}}, ["from", "to"]),
            _tool("sandbox_delete_path", _guide("删除当前会话 Sandbox 中的文件或目录。"),
                  {"path": {"type": "string", "description": "Workspace-relative path"}}, ["path"]),
            _tool("run_shell", _guide(
                      "统一执行入口：默认前台执行并返回输出；`runInBackground=true` 时立即返回"
                      " jobId / jobType / nextStep，不阻塞当前轮次——**按 nextStep 决定后续动作**，"
                      "不要自己猜用 wait 还是探测。"
                      + _shell_batch_hint()
                      + "`cwd` 可指定工作区内的子目录（省略 = 工作区根），不允许 `..` 上溯。"
                      "常驻服务（HTTP / dev server）不会自己退出：不要用 shell_job(wait) 等它，"
                      "要用日志或端口/HTTP 探测确认就绪。"
                      "结束本会话自己启动的进程用 shell_job(stop) / sandbox_kill_process；"
                      "不要按进程名批量结束桌面浏览器（如 chrome / msedge），"
                      "那会连带杀掉用户自己正在用的实例。"
                      "注意：命令不受工作区路径白名单限制，可在沙箱内访问任意路径；"
                      "只有落在当前工作区内的改动才会同步回用户本地目录。"),
                  {"command": {"type": "string", "description": "Program to execute"},
                   "args": {"type": "array", "items": {"type": "string"}},
                   "envs": {"type": "object", "additionalProperties": {"type": "string"}},
                   "cwd": {"type": "string",
                           "description": "工作区内的相对目录；省略为工作区根"},
                   "runInBackground": {"type": "boolean",
                                       "description": "true = 后台执行并返回 jobId"},
                   "timeoutMs": {"type": "integer",
                                 "description": f"前台命令本身的超时（不含 Windows 隔离层启动开销）"
                                                f"，默认 {DEFAULT_COMMAND_TIMEOUT_MS}，"
                                                f"下限 {MIN_COMMAND_TIMEOUT_MS}，"
                                                f"上限 {MAX_COMMAND_TIMEOUT_MS}。"
                                                "**仅前台生效**：runInBackground=true 时后台任务"
                                                "没有总超时，传了也会被忽略（停止请用 shell_job(stop)）。"
                                                "Windows/ASRT 每次执行前要先初始化隔离层"
                                                "（约 1–2 分钟），启动宽限由运行时单独叠加"}},
                  ["command"]),
            _tool("sandbox_run_command", _guide(
                      "在当前工作区目录中前台执行程序，并返回输出（没有工作区的对话则在 work/ 执行）。"
                      "**推荐改用 run_shell**（同一实现，额外支持 cwd 与后台执行）。"
                      "不要按进程名批量结束桌面浏览器（如 chrome / msedge），"
                      "那会连带杀掉用户自己正在用的实例；结束本会话进程用 shell_job(stop) / "
                      "sandbox_kill_process。"
                      "注意：命令不受工作区路径白名单限制，可在沙箱内访问任意路径；"
                      "只有落在当前工作区内的改动才会同步回用户本地目录。"),
                  {"command": {"type": "string", "description": "Program to execute"},
                   "args": {"type": "array", "items": {"type": "string"}},
                   "envs": {"type": "object", "additionalProperties": {"type": "string"}},
                   "timeoutMs": {"type": "integer",
                                 "description": f"前台命令本身的超时（不含 Windows 隔离层启动开销）"
                                                f"，默认 {DEFAULT_COMMAND_TIMEOUT_MS}，"
                                                f"下限 {MIN_COMMAND_TIMEOUT_MS}，"
                                                f"上限 {MAX_COMMAND_TIMEOUT_MS}。"}}, ["command"]),
            _tool("sandbox_start_process", _guide(
                      "在当前工作区目录中启动长期进程（没有工作区的对话则在 work/ 启动）。"
                      "**推荐改用 run_shell(runInBackground=true)**（同一实现，返回同样的 jobId）。"
                      "返回 pid / jobId / logPath / nextStep：按 nextStep 决定是等结束还是做"
                      "就绪探测（常驻服务不会被 wait 等完）；不要用 sleep + 重复执行命令来判断就绪。"),
                  {"command": {"type": "string", "description": "Long-running program"},
                   "args": {"type": "array", "items": {"type": "string"}}}, ["command"]),
            _tool("sandbox_list_processes", _guide("列出当前会话 Sandbox 中正在运行的进程。"), {}, []),
            _tool("sandbox_kill_process", _guide("结束当前会话 Sandbox 中指定 PID 的进程。"),
                  {"pid": {"type": "integer", "description": "Sandbox process ID"}}, ["pid"]),
            _tool("shell_job", _guide(
                      "管理本会话的后台任务（`run_shell(runInBackground=true)` / "
                      "`sandbox_start_process` 启动的那些）。"
                      "action=status 查状态与退出码（附日志尾部）；wait 由服务端等待最多 waitMs"
                      "毫秒后返回（不占模型轮次，任务提前结束会立即返回）；logs 读日志"
                      "（默认尾部 8KB，可用 offset 读增量）；list 列出最近任务；stop 终止任务。"
                      "**wait 只适用于会自己结束的任务**（构建 / 测试 / 一次性脚本）。"
                      "常驻服务（HTTP / dev server）不会退出，wait 只会等到超时——"
                      "它该用 logs 看报错、用端口或 HTTP 探测确认就绪。"
                      "不要用 sleep 固定等待后重复执行原命令。"),
                  {"action": {"type": "string",
                              "enum": ["status", "wait", "logs", "list", "stop"],
                              "description": "status / wait / logs / list / stop"},
                   "jobId": {"type": "string",
                             "description": "start_process 返回的 jobId（list 之外必填）"},
                   "waitMs": {"type": "integer",
                              "description": f"wait 的最长等待毫秒（非负整数，省略或 0 立即返回；"
                                             f"超上限钳到 {MAX_JOB_WAIT_MS} 并以 waitClampedToMs 回报）"},
                   "offset": {"type": "integer",
                              "description": "logs 的字节游标；省略则读尾部"},
                   "maxBytes": {"type": "integer",
                                "description": f"logs 单次读取上限，默认且最大 {job_logs.MAX_READ_BYTES}"}},
                  ["action"]),
            _tool("git", _guide(
                      "在当前会话 Sandbox 的工作区根目录执行 git 命令。支持：只读（status/log/diff/"
                      "show/blame 等）、clone 公网仓库、本地写（add 显式路径 / commit -m 消息）。"
                      "**推送到远端请用 git_push**（沙箱里没有凭据，push/pull 一律被白名单拒绝）。"
                      "clone 到根目录（clone <url> .）要求工作区为空——"
                      "若已有文件会报错，请先与用户确认是否清理，或先克隆到临时目录再用 run_command 移入。"
                      "命令经白名单校验，clone 的 URL 须为公网 https/ssh，内网地址会被拒绝；"
                      "注意 git 操作请用本工具，不要用 run_command。"),
                  {"subcommand": {"type": "string", "description": "git 子命令，如 status / log / diff / clone / add / commit"},
                   "args": {"type": "array", "items": {"type": "string"},
                            "description": "额外参数，如 ['--oneline', '-10']；commit 需含 ['-m', '消息']"}}, ["subcommand"]),
            _tool("git_push", _guide(
                      "把当前工作区**已提交**的改动推送到该工作区绑定的远端仓库（GitHub）。"
                      "推送由后端带着用户已保存的凭据完成，沙箱内不接触凭据，所以这一条不需要也不允许"
                      "用 git 工具执行 push。先 git add + git commit，再调用本工具；"
                      "分支可以换名：branch 是沙箱里的本地分支（留空=当前分支），remoteBranch 是远端"
                      "要更新的分支（留空=与 branch 同名），例如本地 master 推到远端 main 或推到新分支"
                      " docs/readme。禁止强推（--force/--mirror/删远端分支都被拒）。"
                      "若返回 push_non_fast_forward：说明远端该分支已有本地没有的提交（或历史不相关），"
                      "**不要重复重试**，改用一个新的 remoteBranch 推上去再让用户开 PR，或先与用户确认"
                      "是否要基于远端分支重建提交。不确定远端有什么分支时，先调 git_remote_branches。"),
                  {"branch": {"type": "string",
                              "description": "沙箱内的本地分支；留空使用当前分支"},
                   "remoteBranch": {"type": "string",
                                    "description": "远端目标分支；留空则与 branch 同名"}}, []),
            _tool("git_remote_branches", _guide(
                      "只读：查看该工作区绑定的远端仓库有哪些分支、默认分支是哪个（带用户凭据查询）。"
                      "推送前先用它确认远端现状，避免把提交撞到一个历史完全无关的分支上。"
                      "返回 remoteUrl / defaultBranch / branches[{name, sha}]。"),
                  {}, []),
        ]

    async def execute(
        self,
        name: str,
        arguments: dict,
        user_id: str,
        session_id: str,
        workspace_id: str = "",
        context: WorkspaceContext | None = None,
        tool_call_id: str = "",
        request_id: str = "",  # 仅接口兼容（ToolRegistry 统一透传），沙箱不使用
    ) -> str:
        """统一执行入口（附带审计绑定）。

        `tool_call_id` 只用于**归属**：把这次执行与模型的那条 tool_call 对上，
        不参与任何权限判定。绑定用 ContextVar，这样命令层与 git 层不必各自
        再传一遍（漏传一次就会出现"日志里有执行、但不知道属于哪次调用"）。
        """
        token = isolation.audit.bind_tool_call(tool_call_id)
        try:
            return await self._execute(
                name, arguments, user_id, session_id, workspace_id, context
            )
        finally:
            isolation.audit.reset_tool_call(token)

    async def _execute(
        self,
        name: str,
        arguments: dict,
        user_id: str,
        session_id: str,
        workspace_id: str = "",
        context: WorkspaceContext | None = None,
    ) -> str:
        """统一执行入口。

        本次修改：新增 workspace_id 参数（默认空串，向后兼容）——
        Web 场景下模型没有「当前目录」概念，由工具层在文件类工具执行前
        自动把相对路径补全到 workspace/{workspace_id}/ 下，模型无需拼 ID。

        `context`：本次执行的工作区快照（S2）。它决定 `workspace/{id}` 落到
        哪个真实目录——绑定态落在用户目录，未绑定态落在 `workspace-volumes/{id}`。
        缺省 `None` = 调用方没有上下文，路径行为与改造前完全一致。
        **必须由调用方按调用传入**：这里不读注册表、不读绑定记录，
        否则"执行中被换绑"会让同一个 run 的落点漂移。
        """
        handler = getattr(self, f"_op_{name}", None)
        if handler is None:
            return json.dumps({"error": f"unknown sandbox tool: {name}", "kind": TOOL_FAILURE})
        if name == "git_remote_branches":
            # 只读远端查询不起本地沙箱（不需要工作区克隆），但**仍然**经过隔离层：
            # 它要联网且要带凭据，是执行链的一部分，不是"宿主的只读小工具"。
            try:
                return json.dumps(
                    await self._op_git_remote_branches(user_id, workspace_id),
                    ensure_ascii=False,
                )
            except Exception as exc:  # noqa: BLE001 - 与下方统一错误出口一致
                return tool_error_result(name, exc)
        try:
            sandbox = await self._service.workspace(
                user_id, session_id, context=context
            )
        except Exception as exc:  # noqa: BLE001 - 沙箱不可用降级：工具结果返回错误，Agent 转纯文本
            logger.warning("sandbox unavailable tool=%s user=%s error=%s", name, user_id, exc)
            return json.dumps(
                {"error": f"sandbox unavailable: {exc}", "kind": TOOL_FAILURE, "retryable": False},
                ensure_ascii=False,
            )
        try:
            if name in _FILE_TOOLS:
                # 绝对路径先交给附件授权层判定：授权内的走只读读取，授权外的一律拒绝。
                # 必须在路径补全之前做——补全会把 `/home/x/a.pdf` 改写成
                # `workspace/{id}//home/x/a.pdf`，把"没授权"伪装成"路径写错了"。
                absolute = next(
                    (
                        str(arguments.get(key) or "")
                        for key in _PATH_FIELDS.get(name, ())
                        if looks_absolute(str(arguments.get(key) or ""))
                    ),
                    "",
                )
                if absolute:
                    return await self._attachment_call(
                        name,
                        arguments,
                        absolute,
                        user_id=user_id,
                        session_id=session_id,
                        request_id=request_id,
                    )
                # 路径补全对「有没有工作区」都要做。只补有工作区的情况，会留下一个
                # 无工作区会话里**根本写不进文件**的洞：模型写 `app.py` 直接被顶级
                # 目录白名单拒掉，而同轮 shell 的 `cat app.py` 却成功（cwd=work/）。
                arguments = self._complete_arguments(name, arguments, workspace_id)
                if workspace_id:
                    # D1 授权校验：一个 session 只能访问自己的工作区
                    violation = _scope_violation(name, arguments, workspace_id)
                    if violation:
                        logger.warning(
                            "cross-workspace access blocked tool=%s user=%s session=%s workspace=%s: %s",
                            name,
                            user_id,
                            session_id,
                            workspace_id,
                            violation,
                        )
                        return json.dumps(
                            {
                                "error": f"路径越权：{violation}",
                                "kind": COMMAND_ERROR,
                                "retryable": True,
                                "suggestion": (
                                    "只能访问当前工作区内的文件。工作区内相对路径"
                                    "（如 docs/report.md）会自动补全到当前工作区；"
                                    "平台 Skill 用 skills/<目录>/SKILL.md。"
                                    "若本条报的是「without a workspace context」，"
                                    "说明本次会话没有绑定工作区，"
                                    "或让用户先在顶部选择一个工作区。"
                                ),
                            },
                            ensure_ascii=False,
                        )
                # P2-6 敏感路径：.git/.env/私钥/凭据文件一律拒绝（与授权校验正交）。
                # **不再挂在 `and workspace_id` 上**：那个条件让「没有绑定工作区的
                # 会话」完全跳过这层检查，于是 `work/.env` 可写（实测）。安全约束的
                # 覆盖面不能取决于会话有没有选工作区。
                sensitive = _sensitive_path_violation(name, arguments)
                if not sensitive:
                    # 第二遍看真实落点（符号链接 / junction）
                    sensitive = _sensitive_real_violation(
                        sandbox, name, arguments, workspace_id
                    )
                if not sensitive and name == "sandbox_delete_path":
                    # 第三遍按条目展开：`files.remove` 对目录是**递归删除**，
                    # 目标路径干净不代表里面的每一条都干净。
                    # 新增「整棵树」效果的入口时，名字要加到这一行。
                    sensitive = await _sensitive_subtree_violation(
                        sandbox, name, arguments, workspace_id
                    )
                if sensitive:
                    logger.warning(
                        "sensitive path blocked tool=%s user=%s session=%s workspace=%s: %r",
                        name,
                        user_id,
                        session_id,
                        workspace_id,
                        sensitive,
                    )
                    return json.dumps(
                        _sensitive_refusal(
                            f"敏感路径不可访问：{sensitive}",
                            f"路径命中敏感段 {sensitive!r}"
                            "（版本库元数据 / 密钥 / 凭据），任何档位下都不允许"
                            "读写或删除。这是平台的安全约束，重试同一个路径无效；"
                            "请改操作其他文件。",
                        ),
                        ensure_ascii=False,
                    )
            elif name == "git":
                sensitive = _sensitive_git_violation(arguments)
                if sensitive:
                    logger.warning(
                        "sensitive git path blocked user=%s session=%s: %r",
                        user_id,
                        session_id,
                        sensitive,
                    )
                    return json.dumps(
                        _sensitive_refusal(
                            f"敏感路径不可加入版本库：{sensitive}",
                            "该路径属于版本库元数据、密钥或凭据，不允许提交。"
                            "若要提交代码，请只 add 源码与文档路径。",
                        ),
                        ensure_ascii=False,
                    )
            # git 工具需要工作区根作为 cwd，单独分发（其余工具走统一 handler）
            if name == "git":
                result = await self._op_git(sandbox, arguments, workspace_id, user_id)
            elif name == "git_push":
                # 推送不经过沙箱执行：凭据只在后端，这里只传上下文给注入的推送能力
                result = await self._op_git_push(
                    arguments, user_id, session_id, workspace_id
                )
            elif name in _WORKSPACE_SCOPED_TOOLS:
                # 文件类与进程类都带上「当前会话的工作区」。
                # 授权层与执行层必须是同一个上下文——曾经只给了校验、没给执行层，
                # 报出来的两条错互相矛盾。
                result = await handler(sandbox, arguments, workspace_id)
            else:
                result = await handler(sandbox, arguments)
            # 审计：变更类工具都会改动沙箱文件；run_command 还不受路径白名单约束，
            # 因此把上下文 + 参数摘要落日志，便于事后追查越界写入（不记文件正文）
            if name in _MUTATING_TOOLS:
                logger.info(
                    "sandbox_mutation tool=%s user=%s session=%s workspace=%s args=%s",
                    name,
                    user_id,
                    session_id,
                    workspace_id,
                    _audit_digest(arguments),
                )
            return json.dumps(result, ensure_ascii=False)
        except process_registry.PersistenceFailed as exc:
            # 单独一条：这不是"命令写错了"。模型重试同一个命令既不会让目录变成
            # 可写，也不该被鼓励（每次重试都会再起一个进程）。明确告诉它停止。
            terminated = exc.terminated is True
            return json.dumps(
                {
                    "error": (
                        f"后台进程无法登记（pid={exc.entry.pid}）："
                        + ("已终止该进程。" if terminated else "终止未确认，详见审计。")
                    ),
                    "kind": TOOL_FAILURE,
                    "retryable": False,
                    "reason": "background_registration_failed",
                    "detail": exc.rollback_detail or exc.detail,
                    "suggestion": (
                        "这是本机数据目录写入失败导致的，与命令本身无关。"
                        "请检查数据目录下 sandbox/ 是否可写（磁盘空间 / 权限），"
                        "在修复前不要重复启动长期进程。"
                    ),
                },
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001 - 工具错误转为结果返回（业务错误 → command_error，系统故障 → tool_failure）
            return tool_error_result(name, exc)

    def _complete_arguments(
        self, name: str, arguments: dict, workspace_id: str
    ) -> dict:
        """按工具类型补全路径字段，返回新 dict（不污染调用方）。

        本次新增：sandbox_list_files/read/write/mkdir/delete 的 path、
        sandbox_move_path 的 from/to，统一做工作区路径自动补全。
        """
        args = dict(arguments)
        if name == "sandbox_move_path":
            for key in ("from", "to"):
                if key in args:
                    args[key] = _complete_workspace_path(args[key], workspace_id)
        else:
            args["path"] = _complete_workspace_path(args.get("path", ""), workspace_id)
        return args

    # ---- 附件（只读引用） ----

    @staticmethod
    def _tool_error(message: str, suggestion: str = "") -> str:
        payload: dict = {"error": message, "kind": COMMAND_ERROR, "retryable": True}
        if suggestion:
            payload["suggestion"] = suggestion
        return json.dumps(payload, ensure_ascii=False)

    async def _attachment_call(
        self,
        name: str,
        arguments: dict,
        path: str,
        *,
        user_id: str,
        session_id: str,
        request_id: str,
    ) -> str:
        """绝对路径只认「本次 run 显式授权的附件」，而且只允许读。

        这一层就是"产品边界"本身：操作系统允许后端读整块磁盘，但只有用户这次
        亲手选过的文件才在授权表里。模型猜一个 `~/.ssh/id_rsa` 会拿到"不在授权内"，
        而不是文件内容。
        """
        found = attachment_registry.lookup(user_id, session_id, request_id, path)
        if found.attachment is None:
            return self._tool_error(
                found.reason or f"没有可用的附件授权：{path}",
                "只支持读用户本次选择的文件（授权按 user + session + run 绑定）；"
                "工作区内的文件请用 workspace/ 或 work/ 开头的相对路径。",
            )
        attachment = found.attachment
        if name != "sandbox_read_file":
            return self._tool_error(
                f"附件是只读引用，不能用 {name} 修改：{attachment.real_path}",
                "需要改动时：先 sandbox_read_file 读出内容，再写到 workspace/ 下；"
                "不要修改用户的原文件。",
            )
        return json.dumps(
            await self._read_attachment(attachment, arguments), ensure_ascii=False
        )

    async def _read_attachment(self, attachment: Attachment, args: dict) -> dict:
        """读授权文件：只读、逐行流式（不把 100MB 整包读进内存）。"""
        start_line = args.get("offset") or 1
        limit = args.get("limit") or DEFAULT_READ_LINES
        if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line < 1:
            raise ValueError("file offset (start line) must be >= 1")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("file limit (line count) must be positive")

        selected: list[str] = []
        index = 0
        reached_eof = True
        with open(
            attachment.real_path, encoding="utf-8", errors="replace", newline=""
        ) as handle:
            for line in handle:
                index += 1
                if index >= start_line and len(selected) < limit:
                    selected.append(line.rstrip("\r\n"))
                elif len(selected) >= limit:
                    # 读满就不往下扫了：为了报一个总行数把整份文件读完不值得
                    reached_eof = False
                    break
        total_lines = index if reached_eof else None

        if any("\x00" in line for line in selected):
            raise ValueError(
                f"附件 {attachment.name} 看起来是二进制文件（含 NUL 字节），"
                "文件工具只能读文本；需要处理二进制请让 Agent 用 shell（P1）"
            )

        end_line = start_line + len(selected) - 1 if selected else start_line
        numbered = "\n".join(
            f"{start_line + i:>5}│ {line}" for i, line in enumerate(selected)
        )
        result: dict = {
            # 回显真实路径与元数据：模型必须知道自己实际读的是哪个文件
            "path": attachment.real_path,
            "name": attachment.name,
            "size": attachment.size,
            "source": "attachment",
            "readOnly": True,
            "content": numbered,
            "startLine": start_line,
            "endLine": end_line,
            "totalLines": total_lines,
            "omittedBefore": start_line - 1,
            "truncated": total_lines is None or total_lines > end_line,
        }
        if total_lines is not None and start_line > total_lines:
            result["nextSuggestion"] = (
                f"起始行 {start_line} 已超过文件总行数 {total_lines}"
            )
        elif result["truncated"]:
            result["nextSuggestion"] = (
                f"后面还有内容，继续读请传 offset={end_line + 1}"
                "（附件只读；要整体处理请让 shell 复制到工作区）"
            )
        return result

    # ---- 文件操作 ----

    async def _op_sandbox_list_files(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        directory = workspace_path(
            args.get("path", ""), allow_root=True, current_workspace_id=workspace_id
        )
        depth = args.get("depth") or 1
        entries = await sandbox.files.list(directory, depth=depth)
        return {"path": relative_path(directory),
                "entries": [{"name": e.name, "path": relative_path(e.path),
                             "type": "directory" if e.type == FileType.DIR else "file",
                             "size": e.size or 0} for e in entries]}

    async def _op_sandbox_grep(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        target = workspace_path(
            args["path"], allow_root=True, current_workspace_id=workspace_id
        )
        try:
            outcome = await sandbox.files.search(
                target,
                args["pattern"],
                glob_pattern=args.get("glob") or None,
                ignore_case=bool(args.get("ignore_case")),
                literal=bool(args.get("literal")),
                max_matches=int(args.get("max_matches") or 200),
            )
        except ValueError as exc:
            # 正则写错、路径不存在都是**参数问题**：把原话带回去让模型改，
            # 不要伪装成系统故障（那会触发熔断计数，而它其实只是写错了参数）。
            return {
                "path": relative_path(target),
                "error": str(exc),
                "kind": "invalid_search",
                "retryable": True,
            }

        result: dict = {
            "path": relative_path(target),
            "count": len(outcome.hits),
            # 返回**工作区相对路径**：模型可以把这里的 path 直接喂给
            # sandbox_read_file / sandbox_edit_file，不必再做一次路径换算。
            "hits": [
                {"path": relative_path(hit.path), "line": hit.line, "text": hit.text}
                for hit in outcome.hits
            ],
            "filesScanned": outcome.files_scanned,
        }
        if outcome.truncated:
            result["truncated"] = True
            hint = "命中过多已截断：收窄 pattern，或用 glob 限定文件类型"
            if outcome.files_scanned >= 2000:
                hint = "扫描文件数已达上限：把 path 收窄到子目录，不要从工作区根搜"
            result["hint"] = hint
        if outcome.files_skipped:
            result["filesSkipped"] = outcome.files_skipped
        if not outcome.hits:
            result["message"] = (
                "没有匹配。核对大小写与正则语义；搜含 . * ( 的字面串时传 literal=true"
            )
        return result

    async def _op_sandbox_read_file(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        file_path = workspace_path(
            args["path"], allow_root=False, current_workspace_id=workspace_id
        )
        start_line = args.get("offset") or 1  # offset 语义：起始行号（1-based）
        if start_line < 1:
            raise ValueError("file offset (start line) must be >= 1")
        limit = args.get("limit") or DEFAULT_READ_LINES  # limit 语义：读取行数
        if limit < 1:
            raise ValueError("file limit (line count) must be positive")
        try:
            selected, total_lines, end_line = await _read_file_slice(
                sandbox, file_path, start_line, limit
            )
        except FileNotFoundError:
            # 路径不存在：附上父目录实际内容，帮助模型一眼看到正确路径、纠正幻觉
            parent = posixpath.dirname(file_path)
            names = await _list_dir_names(sandbox, parent)
            detail = (
                f"；{relative_path(parent)} 下有: {', '.join(names)}"
                if names
                else f"；{relative_path(parent)} 为空或不存在"
            )
            raise FileNotFoundError(f"路径 {args['path']} 不存在{detail}") from None

        if start_line > total_lines:
            return {
                "path": relative_path(file_path),
                "content": "",
                "totalLines": total_lines,
                "startLine": start_line,
                "endLine": total_lines,
                "omittedBefore": total_lines,
                "omittedAfter": 0,
                "nextSuggestion": f"起始行 {start_line} 已超过文件总行数 {total_lines}",
                "truncated": False,
            }

        # 信封：告诉模型文件总行数、本次读了哪些行、前后省略了多少、下一步该读哪
        numbered = "\n".join(
            f"{start_line + i:>5}│ {line}" for i, line in enumerate(selected)
        )
        omitted_before = start_line - 1
        omitted_after = total_lines - end_line

        # L2 预算（D10）：只有 Skill 正文（`skills/**/{dir}/SKILL.md`）计入，
        # 按**实际返回给模型的字节**累加——分页读同一 Skill 时"数量算 1、体积累加"，
        # 这正是数量与体积必须分开记的原因（只数调用会误杀分页，只数文件可被反复读绕过）。
        denied = self._charge_skill_body(args.get("path"), numbered)
        if denied is not None:
            return denied

        if omitted_after > 0:
            next_start = end_line + 1
            next_end = min(end_line + limit, total_lines)
            suggestion = (
                f"文件共 {total_lines} 行，已读 {start_line}-{end_line}，"
                f"剩余 {omitted_after} 行；建议下次读 {next_start}-{next_end}"
            )
        else:
            suggestion = ""

        return {
            "path": relative_path(file_path),
            "content": numbered,
            "totalLines": total_lines,
            "startLine": start_line,
            "endLine": end_line,
            "omittedBefore": omitted_before,
            "omittedAfter": omitted_after,
            "nextSuggestion": suggestion,
            "truncated": omitted_before > 0 or omitted_after > 0,
        }

    def _charge_skill_body(self, raw_path: object, content: str) -> dict | None:
        """为一次 Skill 正文读取入账；被拒绝时返回**结构化错误字典**。

        为什么返回 dict 而不是抛异常：硬拒绝是预期内的业务边界，模型据此能自救
        （改读片段、或直接依赖 L1 摘要）。抛异常会落进统一错误出口变成 `tool_failure`
        ——那是"系统坏了，别重试"，与"你额度用完了，换个策略"是完全不同的指令。
        `retryable=False` 的理由：原样重试必然还是被拒，白烧一次工具调用。
        """
        key = skill_body_key(raw_path)
        if not key:
            return None
        decision = charge_skill_load(key, len(content.encode("utf-8")))
        if decision is None or decision.allowed:
            # decision 为 None = 当前上下文没绑预算（单测直接调工具）：不计量。
            # 绑定点只有一处（`agentrun.execution.chat`），由测试钉住，不在这里兜底。
            return None
        logger.warning(
            "skill_load_denied path=%s reason=%s bytes=%d",
            key,
            decision.reason,
            len(content.encode("utf-8")),
        )
        return {
            "error": decision.message,
            "kind": COMMAND_ERROR,
            "retryable": False,
            "skill": key,
            "budget": decision.reason,
            "suggestion": (
                "本轮 Skill 正文额度已用完。请勿原样重试：改用 offset/limit 只读必需的片段，"
                "或直接依据指令里的 Skill 摘要行动。"
            ),
        }

    async def _op_sandbox_write_file(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        file_path = workspace_path(
            args["path"], allow_root=False, current_workspace_id=workspace_id
        )
        await sandbox.files.write(file_path, args["content"])
        return {"path": relative_path(file_path), "message": "file saved"}

    async def _op_sandbox_edit_file(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        file_path = workspace_path(
            args["path"], allow_root=False, current_workspace_id=workspace_id
        )
        try:
            batch = _edit_batch(args)
            if batch is None:
                outcome = await sandbox.files.edit(
                    file_path,
                    args["old_string"],
                    args["new_string"],
                    replace_all=bool(args.get("replace_all")),
                )
            else:
                outcome = await sandbox.files.edit_many(file_path, batch)
        except EditMatchError as exc:
            # 结构化失败，不是系统故障：模型把 old_string 写宽一点就能重试。
            # 这里刻意不用 TOOL_FAILURE——那条路会累加熔断计数，参数没写准
            # 不该被算成「工具坏了」。
            payload = {
                "path": relative_path(file_path),
                "error": str(exc),
                "kind": "edit_match_failed",
                "errorCode": exc.code,
                "matchCount": exc.match_count,
                "retryable": True,
            }
            if exc.index is not None:
                # 批量时指出第几个改动块：只修那一块，不要把整组重发一遍。
                payload["editIndex"] = exc.index
            return payload
        result: dict = {
            "path": relative_path(file_path),
            "message": "file edited",
            "replacements": outcome.replacements,
            "diff": outcome.diff,
        }
        if outcome.matched_by != "exact":
            # 换行归一化命中时如实说明：模型据此才知道「没写错，是 CRLF 差异」。
            result["matchedBy"] = outcome.matched_by
        return result

    async def _op_sandbox_make_directory(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        directory = workspace_path(
            args["path"], allow_root=False, current_workspace_id=workspace_id
        )
        await sandbox.files.make_dir(directory)
        return {"path": relative_path(directory), "message": "directory created"}

    async def _op_sandbox_move_path(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        src = workspace_path(
            args["from"], allow_root=False, current_workspace_id=workspace_id
        )
        dst = workspace_path(
            args["to"], allow_root=False, current_workspace_id=workspace_id
        )
        await sandbox.files.rename(src, dst)
        return {"path": relative_path(dst), "message": "path moved"}

    async def _op_sandbox_delete_path(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        file_path = workspace_path(
            args["path"], allow_root=False, current_workspace_id=workspace_id
        )
        await sandbox.files.remove(file_path)
        # 回收空父目录：只删子目录时父目录会留成空壳（列表里名字还在），
        # 极易被误判为「没删掉」。上溯到 workspace/{id} 根为止，非空自然停止。
        reclaimed = await _prune_empty_parents(sandbox, file_path)
        result = {"path": relative_path(file_path), "message": "path deleted"}
        if reclaimed:
            result["reclaimedEmptyDirs"] = reclaimed
        return result

    # ---- 进程操作 ----

    async def _op_sandbox_run_command(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        command = (args.get("command") or "").strip()
        if not command:
            return _missing_command_error()
        blocked = _reject_git_program(command) or reject_global_process_kill(
            _join_argv(command, args.get("args"))
        )
        if blocked:
            return blocked
        requested_timeout, timeout_error = _parse_command_timeout_ms(args)
        if timeout_error is not None:
            return timeout_error
        timeout = requested_timeout
        if timeout < MIN_COMMAND_TIMEOUT_MS:
            # 见 MIN_COMMAND_TIMEOUT_MS：沙箱初始化是环境成本，不是命令成本。
            timeout = MIN_COMMAND_TIMEOUT_MS
        # 上限也必须在这里生效：`run_shell` 是"超集"关系，只在新名字上封顶等于
        # 换个工具名就能把一轮调用卡住半小时——正是本文件开头警告的分叉形态。
        timeout = min(timeout, MAX_COMMAND_TIMEOUT_MS)
        resp = await self._run_foreground(
            sandbox,
            command=command,
            argv=args.get("args"),
            envs=args.get("envs"),
            cwd=_command_cwd(workspace_id),
            timeout_ms=timeout,
        )
        if timeout != requested_timeout:
            resp["timeoutClampedToMs"] = timeout
        # 旧入口也加同一条提示：模型仍会走它（工具还在列表里），不能让这条路径沉默。
        self._append_sleep_hint(sandbox, _join_argv(command, args.get("args")), resp)
        return resp

    async def _run_foreground(
        self,
        sandbox: LocalSandbox,
        *,
        command: str,
        argv: list[str] | None,
        envs: dict[str, str] | None,
        cwd: str,
        timeout_ms: int,
    ) -> dict:
        """前台执行。`sandbox_run_command` 与 `run_shell` 共用同一份实现。

        非零退出是命令的**业务结果**（git 非仓库=128、cat 找不到文件等），不是系统故障：
        `commands.run` 直接返回带 exit_code 的结果对象，不抛异常。下面的判定只在
        `exitCode != 0` 时把 kind 标成 command_error（retryable=True），不能当成
        tool_failure —— 那会 retryable=False 并触发熔断，一次拼错路径就打断整轮。
        """
        result = await sandbox.commands.run(
            _join_argv(command, argv),
            envs=envs,
            cwd=cwd,
            timeout=timeout_ms / 1000,
        )
        stdout, stdout_truncated = _shorten(result.stdout or "")
        stderr, stderr_truncated = _shorten(result.stderr or "")
        resp = {"exitCode": result.exit_code or 0, "stdout": stdout, "stderr": stderr,
                "stdoutTruncated": stdout_truncated, "stderrTruncated": stderr_truncated,
                # 显式标记：本工具不受工作区路径白名单约束（与文件类工具不同），
                # 让模型/UI/日志都能看出"这次调用可能碰到工作区之外的路径"
                "sandboxScope": "unrestricted"}
        # 命令失败（非零退出）或 stderr 含业务错误（伪成功，如 cat 找不到文件）→ retryable，交给模型自救
        suggestion = command_stderr_hint(stderr)
        if resp["exitCode"] != 0 or suggestion:
            resp["kind"] = COMMAND_ERROR
            resp["retryable"] = True
            if suggestion:
                resp["suggestion"] = suggestion
        return resp

    async def _start_background(
        self,
        sandbox: LocalSandbox,
        *,
        command: str,
        argv: list[str] | None,
        envs: dict[str, str] | None,
        cwd: str,
    ) -> dict:
        """后台启动。`sandbox_start_process` 与 `run_shell` 共用。"""
        handle = await sandbox.commands.run(
            _join_argv(command, argv),
            envs=envs,
            cwd=cwd,
            background=True,
        )
        pid = handle.pid if hasattr(handle, "pid") else 0
        # 后台进程的输出落到沙箱内的日志文件。服务没起来时模型得先能看见它的
        # 报错——否则只能靠猜，而"进程起了又没了"极容易被误判成权限/配置问题。
        job = job_registry.find_running(sandbox.process_owner, pid)
        payload = {
            "pid": pid,
            # Job 记录写失败时为空：启动本身已经成功，不该因此报错；
            # 模型仍可用 pid 走 list_processes / kill_process 老路径。
            "jobId": job.job_id if job else "",
            "logPath": getattr(handle, "log_path", "") or "",
        }
        if job is not None:
            # 模型刚拿到 jobId，这一刻正是决定后续动作的节点：把这个任务**属于哪种**
            # 以及**下一步该调什么**直接写进结果。常驻服务不能 wait——wait 等的是
            # 进程退出，而 dev server 根本不会退出（真实 Trace 里就是卡在这里）。
            kind = job_guidance.classify(job.cmd)
            payload["jobType"] = kind
            payload["nextStep"] = job_guidance.next_step(
                kind, job_id=job.job_id, max_wait_ms=MAX_JOB_WAIT_MS
            )
        return payload

    @staticmethod
    def _running_jobs(sandbox: LocalSandbox) -> list[job_registry.Job]:
        return [
            job for job in job_registry.list_jobs(sandbox.process_owner) if not job.finished
        ]

    def _append_sleep_hint(
        self, sandbox: LocalSandbox, command: str, resp: dict
    ) -> None:
        """命令里有固定 `sleep` 且会话里还有运行中的 Job → 追加 `nextStep`。

        只在「确实有后台任务在跑」时才提示：没有任务时的 sleep 可能是等外部服务，
        那条建议对它没有价值，只会变成噪声。这里**不动**命令与结果，只加一个字段
        ——模型的执行预期必须保持完整（它得能对上自己刚才发的那条命令）。
        """
        if not job_guidance.looks_like_sleep_wait(command):
            return
        running = self._running_jobs(sandbox)
        if not running:
            return
        resp["nextStep"] = job_guidance.sleep_wait_hint(
            [(job.job_id, job.cmd) for job in running[:3]]
        )

    async def _op_run_shell(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        """统一执行入口：一个工具覆盖前台与后台。

        与旧的两个工具是**超集**关系：同样的命令、同样返回结构，多出 `cwd` 与
        `runInBackground`。旧名字保留为薄别名，等历史会话里的旧调用自然消失后再下线。
        """
        command = (args.get("command") or "").strip()
        if not command:
            return _missing_command_error()
        blocked = _reject_git_program(command) or reject_global_process_kill(
            _join_argv(command, args.get("args"))
        )
        if blocked:
            return blocked

        cwd, cwd_error = _command_cwd_for(args.get("cwd"), workspace_id)
        if cwd_error:
            return {
                "error": cwd_error,
                "kind": COMMAND_ERROR,
                "retryable": True,
                "suggestion": "cwd 省略即工作区根；只填工作区内的相对路径，不要用 .. 上溯。",
            }

        requested_timeout, timeout_error = _parse_command_timeout_ms(args)
        if timeout_error is not None:
            return timeout_error

        background = bool(args.get("runInBackground") or args.get("run_in_background"))
        if background:
            resp = await self._start_background(
                sandbox,
                command=command,
                argv=args.get("args"),
                envs=args.get("envs"),
                cwd=cwd,
            )
            if args.get("timeoutMs") is not None:
                # 后台任务没有总超时（见 docs/shell-job-pr-plan.md）：参数被忽略这件事
                # 必须说出口——静默丢弃会让模型以为任务到点会自己停下。
                resp["timeoutIgnored"] = True
            return resp

        timeout = requested_timeout
        if timeout < MIN_COMMAND_TIMEOUT_MS:
            # 模型传 20-30s 是把它当命令超时，而这里 68s 花在隔离层初始化上。
            # 钳到下限，并在响应里回报实际值，避免"每条都 124 且看不出原因"。
            timeout = MIN_COMMAND_TIMEOUT_MS
        capped = min(timeout, MAX_COMMAND_TIMEOUT_MS)
        resp = await self._run_foreground(
            sandbox,
            command=command,
            argv=args.get("args"),
            envs=args.get("envs"),
            cwd=cwd,
            timeout_ms=capped,
        )
        if capped != requested_timeout:
            # 明说实际用了多少，而不是静默按上限等 30 分钟：模型据此才知道
            # "这不是超时坏了"，也才知道自己传的小值被抬到了下限。
            # 只在**实际发生钳制**时出现：正常范围带上这个字段，模型会以为
            # 自己的参数永远被改写过，下轮开始乱猜。
            resp["timeoutClampedToMs"] = capped
        self._append_sleep_hint(sandbox, _join_argv(command, args.get("args")), resp)
        return resp

    async def _op_sandbox_start_process(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str = ""
    ) -> dict:
        command = (args.get("command") or "").strip()
        if not command:
            return _missing_command_error()
        blocked = reject_global_process_kill(_join_argv(command, args.get("args")))
        if blocked:
            return blocked
        return await self._start_background(
            sandbox,
            command=command,
            argv=args.get("args"),
            envs=args.get("envs"),
            cwd=_command_cwd(workspace_id),
        )

    async def _op_sandbox_list_processes(self, sandbox: LocalSandbox, args: dict) -> dict:
        processes = await sandbox.commands.list()
        owner = sandbox.process_owner
        items = []
        for p in processes:
            job = job_registry.find_running(owner, p.pid)
            items.append({
                "pid": p.pid,
                "jobId": job.job_id if job else "",
                "command": p.cmd,
                "args": p.args or [],
                "cwd": relative_path(p.cwd) if p.cwd and p.cwd.startswith(WORKSPACE.root) else (p.cwd or ""),
                "tag": p.tag or "",
            })
        return {"processes": items}

    async def _op_sandbox_kill_process(self, sandbox: LocalSandbox, args: dict) -> dict:
        pid = args.get("pid") or 0
        if pid == 0:
            raise ValueError("process ID is required")
        await sandbox.commands.kill(pid)
        return {"pid": pid, "message": "process killed"}

    # ---- 后台任务（Shell Job）----

    @staticmethod
    def _job_view(job: job_registry.Job) -> dict:
        """Job 的对外形状。只用 snake→camel 的展示字段，不暴露内部队列/锁。

        `exitCode` 与 `note` 必须一起给：只看 `exitCode=null` 无法区分"还在跑"
        与"进程没了但拿不到退出码"，而这两者的下一步动作完全不同。
        """
        return {
            "jobId": job.job_id,
            "status": str(job.status),
            "exitCode": job.exit_code,
            "command": job.cmd,
            "cwd": job.cwd,
            "pid": job.pid,
            "startedAt": round(job.started_at, 3),
            "finishedAt": None if job.finished_at is None else round(job.finished_at, 3),
            "durationMs": job.duration_ms,
            "logPath": job.log_path,
            "note": job.note,
        }

    async def _op_shell_job(self, sandbox: LocalSandbox, args: dict) -> dict:
        action = str(args.get("action") or "").strip().lower()
        if action not in {"status", "wait", "logs", "list", "stop"}:
            # 不抛异常：`tool_error_result` 会把 ValueError 归成 `tool_failure`
            # （系统故障、参与熔断），而"参数写错"是模型自己就能改的事。
            return {
                "error": f"unsupported action: {action or '<empty>'}",
                "kind": COMMAND_ERROR,
                "retryable": True,
                "suggestion": "action 只能是 status / wait / logs / list / stop。",
            }
        owner = sandbox.process_owner
        if action == "list":
            items = job_registry.list_jobs(owner)
            return {
                "jobs": [self._job_view(job) for job in items[:20]],
                "count": len(items),
                **({"hint": "仅返回最近 20 条"} if len(items) > 20 else {}),
            }

        job_id = str(args.get("jobId") or args.get("job_id") or "").strip()
        if not job_id:
            return {
                "error": "jobId is required for status / wait / logs / stop",
                "kind": COMMAND_ERROR,
                "retryable": True,
                "suggestion": "用 shell_job(action='list') 查看本会话的 jobId。",
            }
        job = job_registry.get(owner, job_id)
        if job is None:
            # 与"任务失败"区分开：查不到是参数/时序问题，模型应该换一条路（list）
            # 而不是重试同一条命令。
            return {
                "error": f"unknown job: {job_id}",
                "kind": COMMAND_ERROR,
                "retryable": True,
                "suggestion": (
                    "用 shell_job(action='list') 查看本会话的任务。"
                    "Job 记录只保留最近 50 条 / 24 小时；更早的任务请查日志文件。"
                ),
            }

        if action == "status":
            view = self._job_view(job)
            # 状态里直接带日志尾部：模型拿到"失败了"通常下一步就是看日志，
            # 让这一步省掉一次工具往返（一次往返 = 一轮 20 万 token 的请求）。
            view.update(self._log_view(sandbox, job, with_tail=True))
            return view
        if action == "logs":
            return self._logs_view(sandbox, job, args)
        if action == "wait":
            return await self._wait_job(owner, job, args)
        return await self._stop_job(sandbox, owner, job)

    def _log_view(self, sandbox: LocalSandbox, job: job_registry.Job, *, with_tail: bool) -> dict:
        """日志的展示信息。读不到**不报错**：任务本身的状态仍然有效。"""
        if not job.log_path:
            return {"logBytes": 0}
        try:
            real = sandbox.resolve(job.log_path)
        except Exception as exc:  # noqa: BLE001 - 路径异常不该盖掉 Job 状态
            return {"logBytes": 0, "logError": str(exc)}
        try:
            size = real.stat().st_size
        except OSError:
            return {"logBytes": 0}
        view: dict = {"logBytes": size}
        if with_tail:
            tail = job_logs.read_tail(real)
            view.update(
                logTail=tail["text"],
                logTailOffset=tail["offset"],
                logTruncated=tail["truncated"],
            )
        return view

    def _logs_view(self, sandbox: LocalSandbox, job: job_registry.Job, args: dict) -> dict:
        if not job.log_path:
            return {
                "error": "该任务没有日志文件（可能由旧版本启动，或启动即失败）",
                "kind": COMMAND_ERROR,
                "retryable": False,
                "jobId": job.job_id,
            }
        try:
            real = sandbox.resolve(job.log_path)
        except Exception as exc:  # noqa: BLE001
            return {
                "error": f"日志路径无法解析: {exc}",
                "kind": COMMAND_ERROR,
                "retryable": False,
                "jobId": job.job_id,
            }

        try:
            limit = int(args.get("maxBytes") or args.get("max_bytes") or 0) or None
        except (TypeError, ValueError):
            limit = None
        limit = job_logs.MAX_READ_BYTES if limit is None else max(1, min(limit, job_logs.MAX_READ_BYTES))

        raw_offset = args.get("offset")
        try:
            offset = None if raw_offset is None else max(0, int(raw_offset))
        except (TypeError, ValueError):
            offset = None

        if offset is None:
            payload = job_logs.read_tail(real, limit)
            # 尾部读取天然以文件末尾为游标：把 nextOffset 补齐，模型下次就能
            # 只拿增量。`truncated` 表示"前面还有，但本次没给"。
            payload["nextOffset"] = payload["totalBytes"]
            payload["hasMore"] = False
        else:
            payload = job_logs.read_since(real, offset, limit)
        view = self._job_view(job)
        view.update({"logPath": job.log_path, **payload})
        return view

    async def _wait_job(
        self, owner: job_registry.Owner, job: job_registry.Job, args: dict
    ) -> dict:
        """在**服务端**等待任务结束。

        为什么不是 `asyncio.Event`：`main.py` 的语义是"run 结束不回收后台进程"，
        Job 可能由上一个 run 创建，跨 run 没有共享的事件对象。轮询 0.2s 的代价
        远小于"再起一次模型请求"，这也是它相对 `sleep 3; cat ...` 的全部价值。
        """
        requested_wait_ms, wait_error = _parse_wait_ms(args)
        if wait_error is not None:
            return wait_error
        wait_ms = min(requested_wait_ms, MAX_JOB_WAIT_MS)

        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + wait_ms / 1000
        while not job.finished and loop.time() < deadline:
            await asyncio.sleep(JOB_POLL_INTERVAL_S)
            latest = job_registry.get(owner, job.job_id)
            if latest is None:
                break
            job = latest

        view = self._job_view(job)
        view["waitedMs"] = round((loop.time() - started) * 1000)
        if wait_ms != requested_wait_ms:
            # 与 timeoutClampedToMs 同一条规则：只在真的改写过参数时回报。
            view["waitClampedToMs"] = wait_ms
        return view

    async def _stop_job(
        self, sandbox: LocalSandbox, owner: job_registry.Owner, job: job_registry.Job
    ) -> dict:
        if job.finished:
            view = self._job_view(job)
            view["message"] = "job already finished"
            return view
        try:
            await sandbox.commands.kill(job.pid)
        except process_registry.ProcessNotOwned as exc:
            # 进程已退出 / pid 被复用：这不是调用失败。把台账里的终态交回去，
            # 模型据此继续即可——重试 kill 只会得到同样的结论。
            latest = job_registry.get(owner, job.job_id) or job
            view = self._job_view(latest)
            view["message"] = f"not stopped: {exc}"
            return view
        latest = job_registry.get(owner, job.job_id) or job
        view = self._job_view(latest)
        view["message"] = "job stopped"
        return view

    # ---- git（只读 + clone + 本地写，M2/M3）----

    async def _op_git(
        self, sandbox: LocalSandbox, args: dict, workspace_id: str, user_id: str = ""
    ) -> dict:
        """执行 git 命令：白名单 + SSRF + 非交互 env + 提交身份 + 输出脱敏（见 ..gitops）。

        git 需要工作区根作为 cwd，故在 execute() 里单独分发并传入 workspace_id。
        远端写（push/pull）不在本工具开放：沙箱里没有凭据，推送走 git_push。
        """
        if not workspace_id:
            return {"error": "git 需要先选择一个工作区", "kind": COMMAND_ERROR,
                    "retryable": True, "suggestion": "请先在顶部选择工作区，再使用 git 工具。"}
        subcmd = (args.get("subcommand") or "").strip()
        argv = [str(a) for a in (args.get("args") or [])]
        root = WORKSPACE.workspace_path(workspace_id)
        if subcmd == "add":
            # 按条目判定：`git add work/archive` 的路径串一个敏感段都没有，
            # 真正被暂存的是目录里的每一条。问 git 自己（`add -n`）而不是自己
            # 遍历目录——`.gitignore` 与 pathspec 的展开结果只有 git 算得准。
            denial = await self._git_add_sensitive(sandbox, root, argv)
            if denial is not None:
                return denial
        identity = await self._resolve_git_identity(user_id)
        try:
            result = await run_git(
                sandbox,
                root,
                subcmd,
                argv,
                identity=identity,
            )
        except GitCommandRejected as exc:
            return {"error": str(exc), "kind": COMMAND_ERROR, "retryable": True,
                    "suggestion": ("该 git 命令不在白名单内。当前支持：只读（status/log/diff/show/blame…）、"
                                   "clone、本地写（add 显式路径 / commit -m 消息）；"
                                   "推送到远端请改用 git_push 工具。")}
        except CloneUrlRejected as exc:
            return {"error": str(exc), "kind": COMMAND_ERROR, "retryable": True,
                    "suggestion": "clone URL 未通过安全校验：仅支持公网 https/ssh，内网/云元数据端点被拒绝。"}
        stdout, stdout_truncated = _shorten(result["stdout"])
        stderr, stderr_truncated = _shorten(result["stderr"])
        resp = {"exitCode": result["exitCode"], "stdout": stdout, "stderr": stderr,
                "stdoutTruncated": stdout_truncated, "stderrTruncated": stderr_truncated}
        if result["exitCode"] != 0:
            resp["kind"] = COMMAND_ERROR
            resp["retryable"] = True
        return resp

    async def _git_add_sensitive(
        self, sandbox: LocalSandbox, root: str, argv: list[str]
    ) -> dict | None:
        """`add` 前的按条目判定；返回要交回给模型的错误，None 表示放行。

        为什么不能并进 `_sensitive_git_violation`（参数层那个）：参数层只看得到
        `add` 后面写了什么，看不到目录里有什么。两层都要留着——参数层在
        「工作区还不是 git 仓库」时也能拦住 `.env`，而这一层管的是目录展开。
        """
        try:
            planned, plan_error = await plan_git_add(sandbox, root, argv)
        except GitCommandRejected:
            # 白名单本来就会拒这次调用，让它自己报（那套文案更具体）
            return None
        if plan_error:
            return _sensitive_refusal(
                f"无法核对这次 add 会暂存什么，已拒绝：{plan_error}",
                "暂存范围无法确定时不执行写入（说不清会暂存什么，就不能假设它不含密钥）。"
                "请确认工作区是 git 仓库、路径真实存在，或改为 add 明确的具体文件"
                "（不要用目录）。",
                reason="sensitive_path_unverified",
            )
        for path in planned:
            hit = check_path(path)
            if hit:
                logger.warning("sensitive git add blocked path=%s hit=%s", path, hit)
                return _sensitive_refusal(
                    f"敏感路径不可加入版本库：{path}（命中 {hit}）",
                    "这个目录展开后包含密钥、凭据或版本库元数据，add 会把它一并暂存，"
                    "之后 commit + push 就等于外送。请改为 add 明确的具体文件。",
                )
        return None

    async def _op_git_push(
        self, args: dict, user_id: str, session_id: str, workspace_id: str
    ) -> dict:
        """把已提交的改动推送到工作区绑定的远端（不在沙箱里执行）。

        编排在 gitops.orchestrator：沙箱只 `git bundle create`，后端读出 bundle 后
        带凭据 push —— 因此 sandbox 内永远拿不到 token，模型的 prompt injection
        也偷不到凭据。HTTP 的「推送到 GitHub」按钮走的是同一份实现。
        """
        if not workspace_id:
            return {"error": "git_push 需要先选择一个工作区", "kind": COMMAND_ERROR,
                    "retryable": False,
                    "suggestion": "请先在顶部选择工作区，再让 Agent 推送。"}
        if self._push_workspace is None:
            return {"error": "推送能力未注入", "kind": COMMAND_ERROR, "retryable": False,
                    "suggestion": "后端组合根未装配 WorkspacePush，请检查 main.py。"}
        branch = str(args.get("branch") or "").strip()
        remote_branch = str(args.get("remoteBranch") or "").strip()
        try:
            result = await self._push_workspace(
                user_id, session_id, workspace_id, branch, remote_branch
            )
        except Exception as exc:
            # 只有推送编排的业务错误（PushRejected 带 code）转成结果返回；
            # 其它异常原样抛出，由 execute() 兜底成 tool_failure 并留日志 ——
            # 不能把代码 bug 伪装成「推送失败」让模型重试。
            if not hasattr(exc, "code"):
                raise
            return _push_error_payload(exc)
        return {"pushed": True, **result}

    async def _op_git_remote_branches(self, user_id: str, workspace_id: str) -> dict:
        """只读：远端分支列表 + 默认分支（带凭据，只在后端执行）。"""
        if not workspace_id:
            return {"error": "git_remote_branches 需要先选择一个工作区",
                    "kind": COMMAND_ERROR, "retryable": False,
                    "suggestion": "请先在顶部选择工作区。"}
        if self._remote_info is None:
            return {"error": "远端查询能力未注入", "kind": COMMAND_ERROR,
                    "retryable": False,
                    "suggestion": "后端组合根未装配 WorkspacePush，请检查 main.py。"}
        try:
            return await self._remote_info(user_id, workspace_id)
        except Exception as exc:
            if not hasattr(exc, "code"):
                raise
            return _push_error_payload(exc)


# 推送类错误码 → 给模型的「下一步」提示。按 code 查表，避免在 handler 里堆 if 分支。
_PUSH_ERROR_HINTS = {
    "push_non_fast_forward": (
        "远端该分支已有本地没有的提交（或历史完全无关），普通推送被拒，重试无用。"
        "两条合法路径（都不做强推）：① 换一个新分支推上去：git_push(remoteBranch='docs/xxx')，"
        "然后让用户在 GitHub 上开 PR；② 先与用户确认是否要基于远端分支重建提交"
        "（重新 clone 目标分支 → 把改动应用上去 → 再推）。"
        "不确定远端有哪些分支时先调 git_remote_branches。"
    ),
    "git_remote_missing": "让用户去「设置 → 工作区」填写该工作区的仓库 URL。",
    "git_credential_missing": "让用户去「设置」连接 GitHub（需要 repo 写权限的 PAT）。",
    "no_branch": "工作区可能还不是 git 仓库或还没有提交；先 git status 确认，必要时 git add/commit。",
    "sandbox_not_found": "让用户先在对话里让 Agent 运行一次，产生沙箱。",
    "workspace_not_found": "工作区不存在，请用户重新选择工作区。",
}


def _push_error_payload(exc: object) -> dict:
    """把推送类业务错误翻译成工具结果（含 code / retryable / 建议）。"""
    code = str(getattr(exc, "code", ""))
    retryable = bool(getattr(exc, "retryable", False))
    suggestion = _PUSH_ERROR_HINTS.get(code)
    if suggestion is None:
        suggestion = (
            "可读错误后重试一次（网络抖动可直接重试）。"
            if retryable
            else "这是需要用户先处理的配置/环境问题，不要重复调用；直接告诉用户去改什么。"
        )
    return {
        "error": str(exc),
        "code": code,
        "kind": COMMAND_ERROR,
        "retryable": retryable,
        "suggestion": suggestion,
    }


def _shorten(value: str) -> tuple[str, bool]:
    """超长输出做「保首保尾」投影：保留开头与结尾，中间省略（B4）。

    开头是命令起始输出，结尾往往是关键的错误/结果，两端比只保开头信息量更大。
    """
    if len(value) <= MAX_COMMAND_OUTPUT:
        return value, False
    half = MAX_COMMAND_OUTPUT // 2
    omitted = len(value) - 2 * half
    return f"{value[:half]}\n…（中间省略 {omitted} 字符）…\n{value[-half:]}", True

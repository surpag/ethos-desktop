"""工作区根目录：探测与不可变快照。

桌面版的「工作区」就是数据目录下的一个真实目录
（`<data_root>/workspace-volumes/{id}`），没有第二份、也没有外部绑定。
所以这里只回答一个问题：**这个目录此刻能不能用作本次执行的根。**

三层职责分开，因为它们的失效方式不同：

1. `probe_root()` —— 唯一做 I/O 的函数，只回答客观事实。
2. `resolve_state()` —— 纯函数，把探测结果映射成状态。
3. `build_context()` —— 纯函数，产出不可变快照。

**为什么不再有「未绑定 / 已绑定」**：那套状态机是为「给已有工作区绑定用户目录」
设计的（P0-2）。绑定入口移除后，每个工作区的根唯一且已知；留下来的分歧只有
「目录还没建（正常，按需创建）」和「目录建不出来（异常，必须报错）」。
把它们混成一个 `None` 会让执行链退化成静默回退——那正是原来要消灭的行为。
"""

from __future__ import annotations

import errno
import os
import stat as stat_module
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .layout import WORKSPACE
from .volume_backend import default_volume_root


class WorkspaceRootState(str, Enum):
    """本次执行能否使用这个工作区根。"""

    #: 存在且可列举
    READY = "ready"
    #: 还不存在。**不是错误**：目录由执行链按需创建（新工作区的正常状态）。
    NOT_CREATED = "not_created"
    #: 路径存在，但不是目录（被同名文件占了）
    NOT_DIRECTORY = "not_directory"
    #: 权限不足
    DENIED = "denied"
    #: 设备 / 网络不可达，或无法归类
    OFFLINE = "offline"


#: 允许本次执行继续的状态。`NOT_CREATED` 必须在内——把它算作失败，新工作区永远建不出来。
_EXECUTABLE_STATES = frozenset(
    {WorkspaceRootState.READY, WorkspaceRootState.NOT_CREATED}
)


class ProbeReason(str, Enum):
    """探测层的客观结论。不含"该怎么办"——策略在映射表里。"""

    OK = "ok"
    NOT_EXISTS = "not_exists"
    NOT_DIRECTORY = "not_directory"
    PERMISSION_DENIED = "permission_denied"
    DEVICE_UNAVAILABLE = "device_unavailable"
    UNEXPECTED = "unexpected"


@dataclass(frozen=True)
class RootProbe:
    reason: ProbeReason
    #: 原始错误文本（正常时为空）。只用于日志与诊断，不参与判定。
    detail: str = ""


@dataclass(frozen=True)
class WorkspaceContext:
    """一次执行的快照：不可变，run 内只读。"""

    workspace_id: str
    state: WorkspaceRootState
    #: 权威根（真实宿主路径）。`NOT_CREATED` 时也给出目标路径，执行链据此创建。
    root: str
    #: `/home/user/workspace/{id}`，虚拟命名空间里的同一位置
    virtual_root: str
    detail: str = ""
    #: 只用于诊断与 trace，**不参与任何判定**
    captured_at: float = 0.0

    @property
    def executable(self) -> bool:
        return self.state in _EXECUTABLE_STATES


class WorkspaceUnavailableError(RuntimeError):
    """工作区根不可用：本次执行必须失败。

    定义在领域层而不是执行层，因为「根能不能用」是工作区的语义，与具体消费者
    （Agent run / 面板 / 定时任务）无关。带上快照本身，上层既可以只显示文案，
    也可以拿 `state`/`detail` 做更细的诊断。

    `detail` 用于**快照之后**才发生的失效：快照固定的是"这次执行用哪个根"，
    而"根此刻还在不在"是 I/O 事实。两者不能混：快照时探测失败是状态问题，
    执行期间目录被移走是运行期失败（`state` 仍是 ready，但不能继续）。
    """

    def __init__(self, context: WorkspaceContext, detail: str | None = None) -> None:
        self.context = context
        #: 覆盖文案里的原因（`None` = 用快照时的探测详情）
        self.detail = context.detail if detail is None else detail
        super().__init__(
            f"工作区目录不可用（{context.state.value}）："
            f"{self.detail or '未提供具体原因'}。"
            "请确认数据目录可写，或重新创建该工作区。"
        )


# ---- 探测层（唯一 I/O） ----

#: 收口 I/O 入口：测试要模拟"stat 通过但 scandir 失败"只能从这里注入。
_stat = os.stat
_scandir = os.scandir

_DENIED_ERRNOS = {errno.EACCES, errno.EPERM}
_DEVICE_ERRNOS = {
    code
    for code in (
        getattr(errno, "ENODEV", None),
        getattr(errno, "EIO", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "EHOSTDOWN", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETDOWN", None),
        getattr(errno, "ESTALE", None),
    )
    if code is not None
}
#: Windows 网络/设备类错误：53 找不到网络路径、59 意外的网络错误、64 网络名不再可用、
#: 67 找不到网络名、1231 网络位置不可达。权限类只有 5（拒绝访问）。
_DEVICE_WINERRORS = {53, 59, 64, 67, 1231}


def _classify_oserror(exc: OSError) -> ProbeReason:
    """把 `OSError` 归到可区分的几类；认不出来就是 `UNEXPECTED`，不猜。

    **必须按 `winerror` 优先判定**：Windows 上不可达的网络路径
    （`ERROR_BAD_NETPATH` = 53）会被 Python 映射成 `FileNotFoundError` + `errno=2`，
    与"本地路径不存在"的异常形状完全一样（2026-11-20 实测）。只看异常类型的话，
    网络盘掉线会被判成 NOT_EXISTS——错误信息里写"目录不存在"，
    实际是盘不见了，排查方向直接跑偏。
    """
    winerror = getattr(exc, "winerror", None)
    if winerror:
        if winerror == 5:
            return ProbeReason.PERMISSION_DENIED
        if winerror in _DEVICE_WINERRORS:
            return ProbeReason.DEVICE_UNAVAILABLE
        if winerror in (2, 3):  # 找不到文件 / 找不到路径
            return ProbeReason.NOT_EXISTS
        return ProbeReason.UNEXPECTED
    if isinstance(exc, FileNotFoundError):
        return ProbeReason.NOT_EXISTS
    if exc.errno in _DENIED_ERRNOS:
        return ProbeReason.PERMISSION_DENIED
    if exc.errno in _DEVICE_ERRNOS:
        return ProbeReason.DEVICE_UNAVAILABLE
    if exc.errno == errno.ENOENT:
        return ProbeReason.NOT_EXISTS
    return ProbeReason.UNEXPECTED


def probe_root(path: str | Path) -> RootProbe:
    """探测这个路径能否作为工作区根使用。

    顺序不能换：`Path.is_dir()` 会把 `OSError` 吞成 `False`，先调它就把
    "没权限"和"不存在"混成一件事，也丢掉了可诊断的原因。

    两次探测的分工：
    - `os.stat` 回答"存在吗 / 是目录吗"，并保留真实错误；
    - `os.scandir` 回答"能列举吗"。少了这一步，"目录存在且有 stat 权限、但
      没有列举权限"会被判成 ready，然后在第一次读写才炸。
    """
    try:
        info = _stat(path)
    except OSError as exc:
        # 所有异常都交给同一个分类器：按异常类型分支会让"网络盘掉线"
        # （FileNotFoundError + winerror 53）走错分支。
        return RootProbe(_classify_oserror(exc), f"stat: {exc}")

    if not stat_module.S_ISDIR(info.st_mode):
        return RootProbe(ProbeReason.NOT_DIRECTORY, "stat: exists but is not a directory")

    try:
        with _scandir(path):
            pass
    except OSError as exc:
        return RootProbe(_classify_oserror(exc), f"scandir: {exc}")

    return RootProbe(ProbeReason.OK)


# ---- 解析层（纯函数） ----

_STATE_BY_REASON = {
    ProbeReason.OK: WorkspaceRootState.READY,
    # 不存在是正常状态：执行链会创建（见 `_EXECUTABLE_STATES` 的注释）
    ProbeReason.NOT_EXISTS: WorkspaceRootState.NOT_CREATED,
    ProbeReason.NOT_DIRECTORY: WorkspaceRootState.NOT_DIRECTORY,
    ProbeReason.PERMISSION_DENIED: WorkspaceRootState.DENIED,
    ProbeReason.DEVICE_UNAVAILABLE: WorkspaceRootState.OFFLINE,
    ProbeReason.UNEXPECTED: WorkspaceRootState.OFFLINE,
}


def resolve_state(probe: RootProbe) -> WorkspaceRootState:
    """探测结果 → 状态。纯函数，全序（任何输入都有返回值）。"""
    return _STATE_BY_REASON[probe.reason]


def workspace_root_dir(workspace_id: str) -> Path:
    """工作区根的权威路径（未创建时也给出目标路径，不建目录）。

    与 `LocalVolumeBackend.dir_of()` 共用 `default_volume_root()`：两处各写一遍
    就会在某次配置变更后指向不同目录，而症状是「面板看不到 Agent 写的文件」。
    """
    return (default_volume_root() / workspace_id).resolve()


def build_context(
    workspace_id: str,
    probe: RootProbe,
    *,
    now: float | None = None,
) -> WorkspaceContext:
    """产出不可变快照。除 `data_root()` 这个纯配置读取外不碰外部状态。"""
    return WorkspaceContext(
        workspace_id=workspace_id,
        state=resolve_state(probe),
        root=str(workspace_root_dir(workspace_id)),
        virtual_root=WORKSPACE.workspace_path(workspace_id),
        detail=probe.detail,
        captured_at=time.time() if now is None else now,
    )

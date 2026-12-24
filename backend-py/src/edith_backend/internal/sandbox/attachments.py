"""一次性附件授权：把「用户这次选中的本地文件」变成模型可读、但不可写的引用。

## 为什么不是上传

上传是搬字节，O(size)。桌面端后端与用户磁盘在同一台机器上，搬一遍纯属自我加税；
引用是记一个路径，O(1)，与文件大小无关。

## 为什么不能「后端能读就随便读」

后端进程以宿主用户身份运行，天然能读整块磁盘。**操作系统允许 ≠ 产品允许**：
如果工具层不拦，模型只要猜一个 `~/.ssh/id_rsa` 就能读到，而 prompt 里写「不要读
其他文件」不是边界，只是建议。授权必须在工具层强制——本模块就是那个强制点。

## 三条硬约束

1. **绑定 (user_id, session_id, request_id)**：换会话、换 run 都拿不到上一次的授权。
   只记一个路径的授权表等于给整个会话发了永久通行证。
2. **只读**：登记只产生「读」这一种能力。写工具永不查询它（见 `tools.py` 的写入口），
   所以附件不可能被 `sandbox_write_file` 改到；要让模型改，必须先复制进工作区。
3. **规范化后比较**：登记与读取都以真实路径（`realpath`）为准。符号链接、大小写、
   `..` 都不能把未授权路径伪装成已授权；读取时**重新规范化一次**，防止登记之后
   把文件换成指向别处的链接（TOCTOU）。

## 授权过期

正常路径是 run 收尾时 `close(request_id)`。TTL 只是兜底：进程被杀、异常路径漏掉
close 时，授权也不会一直活着。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

#: 单次 run 最多带多少个附件。超过这个数，模型也读不过来，而校验是逐个 stat 的。
MAX_ATTACHMENTS = 20
#: 授权兜底有效期（秒）。正常由 run 收尾的 close() 回收，这里只防"漏回收"。
DEFAULT_TTL_S = 2 * 60 * 60


class AttachmentGrantError(ValueError):
    """授权失败：路径不合法 / 不存在 / 不是普通文件。消息可直接回给用户。"""


@dataclass(frozen=True)
class Attachment:
    """一个被授权的本地文件。"""

    #: 用户给的原始路径（展示用，可能带 `~` 或非规范分隔符）
    path: str
    #: 规范化后的真实路径（读取只认它，也是回给模型的路径）
    real_path: str
    name: str
    size: int

    def to_public(self) -> dict:
        return {
            "path": self.real_path,
            "name": self.name,
            "size": self.size,
            "readOnly": True,
        }


@dataclass(frozen=True)
class Lookup:
    """一次读取授权的判定结果。`reason` 非空时 `attachment` 必为空。"""

    attachment: Attachment | None = None
    reason: str = ""


@dataclass
class Grant:
    """某次 run 的授权集合。"""

    user_id: str
    session_id: str
    request_id: str
    expires_at: float
    #: 输入路径（规范化）→ 附件。用于「用户给的写法」直接命中
    by_input: dict[str, Attachment] = field(default_factory=dict)
    #: 真实路径（规范化）→ 附件。用于「用户给了等价写法」也能命中
    by_real: dict[str, Attachment] = field(default_factory=dict)


def looks_absolute(path: str) -> bool:
    """是否是绝对路径（POSIX / 盘符 / UNC）。用于把附件路径与沙箱虚拟路径分开。"""
    text = (path or "").strip()
    if not text:
        return False
    if text.startswith("/") or text.startswith("\\\\"):
        return True
    return len(text) > 1 and text[1] == ":"


def _key(path: str) -> str:
    """比较用的规范化键：Windows 大小写不敏感，所以统一 normcase。"""
    return os.path.normcase(os.path.normpath(path))


class AttachmentRegistry:
    """进程内的授权表，按 (user_id, session_id, request_id) 索引。

    为什么与 `RunPlanRegistry` 一样放进程内：ToolRegistry.execute 只拿得到
    user_id / session_id / request_id，拿不到"这个文件是谁选的"这一上下文；
    而同一会话的 run 由 SessionLanes 串行，不存在同 key 并发的两种授权。
    多副本部署时这张表不共享（与 workspace_lanes 同一边界）。
    """

    def __init__(self) -> None:
        self._grants: dict[tuple[str, str, str], Grant] = {}

    # ---- 写：登记 ----
    def grant(
        self,
        *,
        user_id: str,
        session_id: str,
        request_id: str,
        paths: list[str],
        ttl_s: int = DEFAULT_TTL_S,
    ) -> list[Attachment]:
        """校验并登记一批本地文件。任何一项不合法 → 整体失败（不半授权）。

        为什么整体失败：附件是用户一次选择的整体，部分成功会让"消息里说有 3 个
        附件、实际只能读 2 个"变成静默差异——模型与用户都无从发现。
        """
        if not paths:
            return []
        if len(paths) > MAX_ATTACHMENTS:
            raise AttachmentGrantError(
                f"一次最多带 {MAX_ATTACHMENTS} 个附件（收到 {len(paths)} 个）"
            )

        entries: list[Attachment] = []
        by_input: dict[str, Attachment] = {}
        by_real: dict[str, Attachment] = {}
        for raw in paths:
            text = str(raw or "").strip()
            if not text:
                raise AttachmentGrantError("附件路径不能为空")
            if not looks_absolute(text):
                # 相对路径没有可信基准（后端 cwd 不是用户选文件的位置），拒绝而不是猜
                raise AttachmentGrantError(f"附件必须是绝对路径：{text}")
            try:
                real = Path(text).expanduser().resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise AttachmentGrantError(f"附件不可访问：{text}（{exc}）") from exc
            if not real.is_file():
                raise AttachmentGrantError(
                    f"只支持单个文件：{text} 不是普通文件（目录请用工作区）"
                )
            try:
                size = real.stat().st_size
            except OSError as exc:
                raise AttachmentGrantError(f"附件不可访问：{text}（{exc}）") from exc

            entry = Attachment(
                path=text, real_path=str(real), name=real.name, size=size
            )
            entries.append(entry)
            by_input[_key(text)] = entry
            by_real[_key(str(real))] = entry

        grant = Grant(
            user_id=user_id,
            session_id=session_id,
            request_id=request_id,
            expires_at=time.time() + ttl_s,
            by_input=by_input,
            by_real=by_real,
        )
        self._grants[(user_id, session_id, request_id)] = grant
        logger.info(
            "attachments_granted request_id=%s count=%d names=%s",
            request_id,
            len(entries),
            ",".join(entry.name for entry in entries[:5]),
        )
        return entries

    # ---- 读：判定 ----
    def entries(
        self, user_id: str, session_id: str, request_id: str
    ) -> list[Attachment]:
        grant = self._live(user_id, session_id, request_id)
        if grant is None:
            return []
        seen: dict[str, Attachment] = {}
        for entry in grant.by_real.values():
            seen[_key(entry.real_path)] = entry
        return list(seen.values())

    def lookup(
        self, user_id: str, session_id: str, request_id: str, path: str
    ) -> Lookup:
        """判定这个路径能不能读。返回原因而不是抛异常：调用方要把它变成工具结果。"""
        text = (path or "").strip()
        if not text:
            return Lookup(reason="附件路径为空")
        if not looks_absolute(text):
            # 相对/沙箱虚拟路径不走附件通道，交回沙箱路径解析
            return Lookup()

        grant = self._live(user_id, session_id, request_id)
        if grant is None:
            return Lookup(
                reason=(
                    "这个路径没有本次运行的附件授权（授权按 user + session + run 绑定，"
                    "换一轮对话就失效）。请让用户重新选择文件，或改用工作区内的相对路径。"
                )
            )

        entry = grant.by_input.get(_key(text))
        if entry is None:
            # 用户可能给的是链接、`..` 或大小写不同的等价写法：按真实落点再找一次
            try:
                real = Path(text).expanduser().resolve(strict=True)
            except (OSError, RuntimeError):
                return Lookup(reason=f"文件不存在或不可访问：{text}")
            entry = grant.by_real.get(_key(str(real)))
            if entry is None:
                return Lookup(
                    reason=(
                        f"路径不在本次附件授权内：{text}。"
                        "只能读用户本次明确选择的文件，不能读取其他本地路径。"
                    )
                )
        # 复核真实落点没被换掉（TOCTOU）：登记的是文件 A，读取时不能变成文件 B
        try:
            current = str(Path(entry.real_path).resolve(strict=True))
        except (OSError, RuntimeError):
            return Lookup(reason=f"附件已被移动或删除：{entry.real_path}")
        if _key(current) != _key(entry.real_path):
            return Lookup(
                reason=(
                    f"附件指向发生变化：{entry.path} 现在解析到 {current}。"
                    "为避免通过链接绕过授权，本次拒绝读取。"
                )
            )
        return Lookup(attachment=entry)

    def close(self, request_id: str) -> None:
        """run 收尾：回收该 run 的所有授权（跨用户同 request_id 不会出现）。"""
        if not request_id:
            return
        dropped = [key for key in self._grants if key[2] == request_id]
        for key in dropped:
            self._grants.pop(key, None)
        if dropped:
            logger.info("attachments_closed request_id=%s grants=%d", request_id, len(dropped))

    def reset(self) -> None:
        """测试用：清空全部授权。"""
        self._grants.clear()

    def _live(self, user_id: str, session_id: str, request_id: str) -> Grant | None:
        key = (user_id, session_id, request_id)
        grant = self._grants.get(key)
        if grant is None:
            return None
        if grant.expires_at <= time.time():
            self._grants.pop(key, None)
            logger.info("attachments_expired request_id=%s", request_id)
            return None
        return grant


#: 进程级单例。与 `sandbox/jobs.py` 的台账同一套边界：桌面单进程、run 内串行。
registry = AttachmentRegistry()


def reset() -> None:
    registry.reset()

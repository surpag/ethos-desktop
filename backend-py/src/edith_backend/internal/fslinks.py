"""目录联接（junction / symlink）的最小工具集。

## 为什么单独成模块

`workspace` 与 `sandbox` 都需要它：沙箱要把 `{root}/workspace` 接到
`workspace-volumes`，工作区要把某个 `{id}` 接到用户选的本地目录。前者在
`sandbox`（上层），后者在 `workspace`（下层），下层不能反向 import 上层，
所以这段逻辑必须待在两者之下。

`_is_link` **已合并到这里**（2026-12-12）：`sandbox/local.py` 不再自带一份，
改成 `from ..fslinks import _is_link`。合并的动机是两份实现正在被不同用途
依赖——搜索遍历用它决定"要不要进入/读取"，挂载摘除用它决定"能不能删"，
任何一边单独改了判据，另一边的安全性就悄悄失配，而这种失配没有测试以外的
发现途径。

剩下的 `_make_link` / `_link_target` / `_same_dir` / `_unlink_mount` 在
`local.py` 里仍各有一份，**尚未合并**：那几段是挂载建立/重建/回读的核心路径，
收益只是少一份重复，风险却是"沙箱突然看不到工作区文件"。要合并时同样是把
local.py 的定义删掉、改成从这里 import，一次完成。

## 一条硬规则

**摘链接只能摘链接本身，绝不能递归**。`shutil.rmtree` 会顺着联接把目标目录
（也就是用户自己的源码）整个删掉。所有删除路径都必须先过 `_is_link`，
再走 `_unlink_mount`。

`Path.is_symlink()` 对 Windows junction 返回 False —— junction 是 reparse
point 而不是 symlink，所以判断必须看 `FILE_ATTRIBUTE_REPARSE_POINT` 位。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _is_link(path: Path) -> bool:
    """判断是不是目录联接 / 符号链接。

    `Path.is_symlink()` 对 Windows junction 返回 False（junction 是 reparse point，
    不是 symlink），所以还要看 stat 的 FILE_ATTRIBUTE_REPARSE_POINT 位。
    """
    try:
        if path.is_symlink():
            return True
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def _make_link(link: Path, target: Path) -> bool:
    """建目录联接（Windows）或符号链接（POSIX）。失败返回 False，由调用方决定告警。"""
    if sys.platform != "win32":
        try:
            os.symlink(target, link, target_is_directory=True)
            return True
        except OSError:
            return False
    # mklink 是 cmd 内建命令，必须经 cmd /c；/J 的联接不需要管理员权限。
    try:
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and link.exists()


def _link_target_text(raw: str) -> str:
    """把 `os.readlink` 的原始字符串变成可直接使用的**绝对路径写法**。

    `os.readlink` 在 Windows 上返回的是 Win32 扩展路径，三种形态各有正确解法：

    | 读回形态 | 目标 |
    | --- | --- |
    | `\\\\?\\C:\\dir`（单盘符） | 剥前缀 → `C:\\dir` |
    | `\\\\?\\UNC\\server\\share\\dir` | 还原标准 UNC → `\\\\server\\share\\dir` |
    | `\\\\?\\Volume{…}\\dir`、`\\\\?\\GLOBALROOT\\…` | **原样保留** |

    前两种剥前缀是"还原常规写法"，第三种不同：`\\\\?\\Volume{...}` 里的
    `Volume{...}` 是设备名而不是相对路径片段，剥掉 `\\\\?\\` 会把整条路径变成
    相对路径（实测 `Path("Volume{...}\\dir").is_absolute()` 为 False），
    随后被拼到挂载点父目录下，变成一条凭空编造的路径——于是这种挂载每次检查
    都被判成"指向错误"并重建一次。保留前缀时三种形态都是绝对路径
    （实测 `is_absolute()` 均为 True），交给 `_same_dir` 用 `resolve()` 比较即可。
    """
    if raw.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[len("\\\\?\\UNC\\") :]
    # 只剥「盘符 + 冒号」这一种：`\\?\C:\…`。字母表以外的一律不动。
    if len(raw) > 6 and raw.startswith("\\\\?\\") and raw[4].isalpha() and raw[5] == ":":
        return raw[4:]
    return raw


def _link_target(link: Path) -> Path | None:
    """读取目录联接 / 符号链接指向的目标；读不到返回 None。

    用 `os.readlink` 而不是 `Path.resolve()`：resolve 会**跟随**链接，健康时
    直接把目标内容当成链接自身的位置，判断"链接指哪"就绕了远路；而目标不存在时
    它给回的是一个无法展开的短名路径，跟规范路径比必然不等——正好把"健康"
    和"损坏"糊成同一种结果。

    Windows 上 readlink 返回带 `\\\\?\\` 扩展前缀的形式，而且沿用创建时写的路径
    形状（可能是 8.3 短名），所以调用方拿到后还要按 `_same_dir` 归一比较。
    POSIX 的相对符号链接按规范相对于**链接所在目录**解析，不是进程 cwd。
    """
    try:
        raw = os.readlink(link)
    except OSError:
        return None
    text = _link_target_text(raw)
    candidate = Path(text)
    # 只有真正的相对目标才拼链接所在目录。`\\?\…` 形态已实测均为绝对路径，
    # 这里再挡一次前缀，避免某天 Path 解析规则变动把设备路径拼坏。
    if not candidate.is_absolute() and not text.startswith("\\\\?\\"):
        candidate = link.parent / candidate
    return candidate


def _same_dir(left: Path, right: Path) -> bool:
    """两个路径是否指向同一个目录（跟随联接，忽略大小写与 8.3 别名）。

    只用 `Path.resolve()` 不够：目标不存在时它展开不了短名，两次同一目录的
    写法会判不等。所以再退一步按 normcase + abspath 比一次——两种都失配，
    才认定不是同一个目录。

    **这个降级分支是字符串等价，不是文件系统对象身份验证**（没有 file id /
    volume serial 参与），所以它只能用来回答"要不要保留一个已存在的挂载"，
    绝不能拿它当删除的依据。真正的安全依据是 `_unlink_mount` 里的
    「只摘链接项、不递归」——即使这里判错了，代价也只是多重挂一次、
    或重建一个本来健康的联接，不会动到任何用户数据。
    """
    try:
        if left.resolve(strict=False) == right.resolve(strict=False):
            return True
    except OSError:
        pass
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
        os.path.abspath(str(right))
    )


def _unlink_mount(link: Path) -> bool:
    """摘掉挂载联接**本身**，绝不触碰它指向的目录。

    顺序是 rmdir → unlink：junction 与目录符号链接在 Windows 上都能用 rmdir
    摘掉（只删链接项，不递归目标），POSIX 上的符号链接只认 unlink。
    **绝不能换成 `shutil.rmtree`**：那会顺着链接把用户目录整个删掉——
    这正是 `remove()` 要递归时先断链接的原因。

    非链接一律拒绝：空实体目录也能被 rmdir 删掉，但那属于用户数据。
    """
    if not _is_link(link):
        logger.warning("refuse to unlink non-link mount: %s", link)
        return False
    try:
        os.rmdir(link)
        return True
    except OSError:
        pass
    try:
        link.unlink()
        return True
    except OSError as exc:
        logger.warning("failed to unlink mount %s: %s", link, exc)
        return False


def _verify_mount(mount: Path, target: Path) -> bool:
    """回读挂载点：它此刻真的指向 `target` 吗。

    这是"返回即承诺"的**唯一**依据——不靠自己刚做过什么，靠事后读回的事实。
    """
    current = _link_target(mount)
    return current is not None and _same_dir(current, target)

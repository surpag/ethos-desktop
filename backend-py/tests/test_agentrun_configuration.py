"""系统提示里的「绑定仓库」注入与远端 URL 描述。

不需要真的跑一次 run：这里只有纯函数 + 一个字典来源。
两条安全边界要锁住：

1. URL 里的 `user:pass@` **绝不能**进 prompt（那等于把凭据写进模型上下文）；
2. 未绑定 / 读不到 / 读库报错时，prompt 不追加任何东西（保持改造前的行为）。
"""

from __future__ import annotations

import asyncio

from edith_backend.internal.agentrun.configuration import (
    RunConfigurations,
    describe_remote,
)


def test_describe_remote_strips_dot_git() -> None:
    assert describe_remote("https://github.com/surpag/test5.git") == "surpag/test5（github.com）"


def test_describe_remote_keeps_first_two_path_segments() -> None:
    """非 GitHub 平台也可能有多级 namespace，只取前两段，不强绑 GitHub 语义。"""
    assert describe_remote("https://gitlab.com/group/sub/project.git") == "group/sub（gitlab.com）"


def test_describe_remote_never_leaks_credentials() -> None:
    described = describe_remote("https://user:secret@github.com/surpag/test5.git")
    assert described == "surpag/test5（github.com）"
    assert "secret" not in described
    assert "user:" not in described


def test_describe_remote_handles_empty_and_garbage() -> None:
    assert describe_remote("") == ""
    assert describe_remote("not a url") == ""


class _RecordSource:
    def __init__(self, metadata: dict) -> None:
        self._metadata = metadata
        self.reads = 0

    async def get(self, user_id: str, workspace_id: str) -> dict:
        self.reads += 1
        return {"metadata": self._metadata}


def _configs(source) -> RunConfigurations:
    return RunConfigurations(None, None, None, workspace_records=source)


def test_bound_remote_is_read_from_workspace_metadata() -> None:
    source = _RecordSource({"gitRemoteUrl": "https://github.com/surpag/test5.git"})
    assert asyncio.run(_configs(source)._bound_remote("u", "w")) == "surpag/test5（github.com）"
    assert source.reads == 1


def test_unbound_workspace_returns_empty() -> None:
    assert asyncio.run(_configs(_RecordSource({"folderName": "test5"}))._bound_remote("u", "w")) == ""


def test_missing_source_returns_empty() -> None:
    assert asyncio.run(_configs(None)._bound_remote("u", "w")) == ""


def test_source_error_does_not_break_run() -> None:
    class _Boom:
        async def get(self, user_id: str, workspace_id: str) -> dict:
            raise RuntimeError("db down")

    assert asyncio.run(_configs(_Boom())._bound_remote("u", "w")) == ""

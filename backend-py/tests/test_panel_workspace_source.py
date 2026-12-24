"""文件面板的数据来源与执行链同源。

工作区根唯一：`<data_root>/workspace-volumes/{id}`。面板直读本地磁盘，
本地没有时回落到沙箱——两者映射的是同一个目录，所以回落不会读到"另一份数据"。

这组用例走真正的 `TestClient`，因为要验证的是 HTTP 层的组合行为
（归属校验 → 本地直读 → 沙箱回落），不是纯函数。
"""

from __future__ import annotations

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from edith_backend.config import data_root

USER = "panel-source-user"


def _create_workspace(client: TestClient, session: str) -> str:
    created = client.post(
        "/internal/workspaces",
        json={
            "userId": USER,
            # 同一用户下工作区名唯一：用会话名区分，避免测试之间互相撞名
            "name": f"proj-{session}",
            "sessionId": session,
        },
    )
    assert created.status_code == 200, created.text
    return created.json()["workspaceId"]


def _workspace_dir(workspace_id: str, files: dict[str, str] | None = None) -> Path:
    root = data_root() / "workspace-volumes" / workspace_id
    root.mkdir(parents=True, exist_ok=True)
    for name, content in (files or {}).items():
        (root / name).write_text(content, encoding="utf-8")
    return root


def test_panel_lists_workspace_directory(client: TestClient) -> None:
    workspace_id = _create_workspace(client, "sess-list")
    _workspace_dir(workspace_id, {"a.txt": "hi"})

    response = client.get(
        "/internal/sandbox/files",
        params={
            "userId": USER,
            "sessionId": "sess-list",
            "path": f"workspace/{workspace_id}",
        },
    )
    assert response.status_code == 200, response.text
    assert [entry["name"] for entry in response.json()["entries"]] == ["a.txt"]


def test_panel_reads_workspace_file_content(client: TestClient) -> None:
    workspace_id = _create_workspace(client, "sess-read")
    _workspace_dir(workspace_id, {"note.md": "# hello"})

    response = client.get(
        "/internal/sandbox/files/content",
        params={
            "userId": USER,
            "sessionId": "sess-read",
            "path": f"workspace/{workspace_id}/note.md",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "# hello"


def test_panel_404_when_file_missing(client: TestClient) -> None:
    """文件不存在就是不存在（404），不是"去别处找找"。"""
    workspace_id = _create_workspace(client, "sess-404")
    _workspace_dir(workspace_id, {"a.txt": "hi"})

    response = client.get(
        "/internal/sandbox/files/content",
        params={
            "userId": USER,
            "sessionId": "sess-404",
            "path": f"workspace/{workspace_id}/nope.txt",
        },
    )
    assert response.status_code == 404, response.text
    assert response.json()["type"] == "file_not_found"


def test_panel_recovers_after_directory_removed(client: TestClient) -> None:
    """目录被删不是"工作区坏了"：新工作区本来就没有目录，沙箱会按需重建。

    这与「绑定目录消失必须报错」是两种不同的语义——那里权威根在用户手上，
    这里由我们自己管理，重建是安全的。
    """
    workspace_id = _create_workspace(client, "sess-gone")
    root = _workspace_dir(workspace_id, {"a.txt": "hi"})
    shutil.rmtree(root)

    response = client.get(
        "/internal/sandbox/files",
        params={
            "userId": USER,
            "sessionId": "sess-gone",
            "path": f"workspace/{workspace_id}",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["entries"] == []

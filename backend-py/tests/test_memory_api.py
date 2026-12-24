"""记忆管理接口的 HTTP 测试。

重点在三件契约之外的约定：
1. `userId` 必填，且**越权一律 404**（403 等于确认「这个 id 存在但不是你的」）；
2. workspace 作用域必须校验工作区归属，不然能把记忆注入到别人的项目里；
3. 冲突（改成与已有 active 相同内容）返回 409，而不是静默覆盖。

注：项目把请求体/参数校验失败统一折成 400（见 `internal/http_utils.py`），
所以「缺 userId」断言 400 而不是 422——测试跟实现走，不跟理想走。
"""

from __future__ import annotations


def _create_workspace(client, user_id: str, name: str) -> str:
    resp = client.post(
        "/internal/workspaces", json={"userId": user_id, "name": name}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["workspaceId"]


def _create_memory(client, **body):
    return client.post("/internal/memories", json=body)


# ---------------------------------------------------------------- 契约


def test_list_requires_user_id(client) -> None:
    """缺 userId → 400（统一校验失败码），不返回任何数据。"""
    resp = client.get("/internal/memories")
    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_request"


def test_create_returns_camel_case(client) -> None:
    """响应键为 camelCase：scopeId / createdAt / supersededBy。"""
    resp = _create_memory(
        client,
        userId="u-api-camel",
        scope="user",
        content="响应都用 camelCase",
    )
    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["created"] is True
    assert created["status"] == "active"

    detail = client.get(
        f"/internal/memories/{created['id']}", params={"userId": "u-api-camel"}
    )
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["scopeId"] == ""
    assert "createdAt" in payload and "updatedAt" in payload
    assert "supersededBy" in payload
    assert payload["content"] == "响应都用 camelCase"
    assert payload["evidence"] == []


def test_create_is_idempotent(client) -> None:
    """同作用域同内容第二次创建返回 created=false，id 指向已有那条。"""
    body = {
        "userId": "u-api-idem",
        "scope": "user",
        "content": "幂等创建",
    }
    first = _create_memory(client, **body).json()
    second = _create_memory(client, **body).json()
    assert first["created"] is True
    assert second["created"] is False
    assert second["id"] == first["id"]


def test_invalid_category_is_rejected(client) -> None:
    resp = _create_memory(
        client,
        userId="u-api-bad",
        scope="user",
        content="分类不合法",
        category="不存在的分类",
    )
    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_request"


def test_content_too_long_is_rejected(client) -> None:
    resp = _create_memory(
        client,
        userId="u-api-long",
        scope="user",
        content="很长" * 200,
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------- 隔离


def test_get_other_user_memory_is_404(client) -> None:
    """别人的 id 一律 404（不是 403）：不确认该 id 是否存在。"""
    created = _create_memory(
        client, userId="u-api-owner", scope="user", content="只属于我"
    ).json()

    resp = client.get(
        f"/internal/memories/{created['id']}", params={"userId": "u-api-stranger"}
    )
    assert resp.status_code == 404

    resp = client.delete(
        f"/internal/memories/{created['id']}", params={"userId": "u-api-stranger"}
    )
    assert resp.status_code == 404

    # 原行未被改动
    resp = client.get(
        f"/internal/memories/{created['id']}", params={"userId": "u-api-owner"}
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"


def test_workspace_scope_requires_owned_workspace(client) -> None:
    """不存在或不属于该 user 的 workspace → 404，两条路径不可区分。"""
    workspace_id = _create_workspace(client, "u-api-ws-owner", "归属校验工作区")

    resp = _create_memory(
        client,
        userId="u-api-ws-owner",
        scope="workspace",
        scopeId="not-a-real-workspace",
        content="写进不存在的项目",
    )
    assert resp.status_code == 404

    resp = _create_memory(
        client,
        userId="u-api-ws-intruder",
        scope="workspace",
        scopeId=workspace_id,
        content="写进别人的项目",
    )
    assert resp.status_code == 404

    # 缺 scopeId
    resp = _create_memory(
        client, userId="u-api-ws-owner", scope="workspace", content="没有指定项目"
    )
    assert resp.status_code == 400

    # 自己的项目：成功
    resp = _create_memory(
        client,
        userId="u-api-ws-owner",
        scope="workspace",
        scopeId=workspace_id,
        content="这个项目用 uv",
    )
    assert resp.status_code == 200
    assert resp.json()["created"] is True


def test_user_scope_ignores_scope_id(client) -> None:
    """user 级强制空串：存进 scope_id 的行在召回时两边都不命中。"""
    resp = _create_memory(
        client,
        userId="u-api-user-scope",
        scope="user",
        scopeId="w-should-be-ignored",
        content="用户级偏好",
    )
    assert resp.status_code == 200
    detail = client.get(
        f"/internal/memories/{resp.json()['id']}", params={"userId": "u-api-user-scope"}
    ).json()
    assert detail["scopeId"] == ""


# ---------------------------------------------------------------- 编辑与删除


def test_patch_conflicting_content_is_409(client) -> None:
    """改成与已有 active 相同内容 → 409，原行保持不变。"""
    user_id = "u-api-conflict"
    first = _create_memory(
        client, userId=user_id, scope="user", content="用 pnpm"
    ).json()
    second = _create_memory(
        client, userId=user_id, scope="user", content="用 npm"
    ).json()

    resp = client.patch(
        f"/internal/memories/{second['id']}",
        json={"userId": user_id, "content": "用 pnpm"},
    )
    assert resp.status_code == 409
    assert resp.json()["type"] == "memory_conflict"

    detail = client.get(
        f"/internal/memories/{second['id']}", params={"userId": user_id}
    ).json()
    assert detail["content"] == "用 npm"
    assert first["id"] != second["id"]


def test_delete_is_soft(client) -> None:
    """DELETE 只是置 revoked：行与证据仍在，GET 取得到。"""
    user_id = "u-api-soft"
    created = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="会被撤销的记忆",
        evidence=[{"quote": "用户原话"}],
    ).json()

    resp = client.delete(
        f"/internal/memories/{created['id']}", params={"userId": user_id}
    )
    assert resp.status_code == 200
    assert resp.json() == {"id": created["id"], "status": "revoked"}

    detail = client.get(
        f"/internal/memories/{created['id']}", params={"userId": user_id}
    )
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["status"] == "revoked"
    assert payload["evidence"][0]["quote"] == "用户原话"

    # 默认列表只看 active
    listing = client.get("/internal/memories", params={"userId": user_id}).json()
    assert listing["total"] == 0
    # 显式要 all 才看得到
    listing = client.get(
        "/internal/memories", params={"userId": user_id, "status": "all"}
    ).json()
    assert listing["total"] == 1


def test_evidence_endpoint_returns_quotes(client) -> None:
    user_id = "u-api-evidence"
    created = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="使用 SQLite",
        evidence=[
            {"quote": "别上 PostgreSQL", "messageId": 11},
            {"quote": "桌面端装不动服务", "sessionId": "s-1"},
        ],
    ).json()

    resp = client.get(
        f"/internal/memories/{created['id']}/evidence", params={"userId": user_id}
    )
    assert resp.status_code == 200
    evidence = resp.json()["evidence"]
    assert [item["quote"] for item in evidence] == [
        "别上 PostgreSQL",
        "桌面端装不动服务",
    ]
    assert evidence[0]["messageId"] == 11
    assert evidence[1]["sessionId"] == "s-1"

    # 别人的 id → 404，不泄露证据
    resp = client.get(
        f"/internal/memories/{created['id']}/evidence",
        params={"userId": "u-api-stranger"},
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------- 列表与计数


def test_list_filters_and_total(client) -> None:
    user_id = "u-api-list"
    _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="用 ruff 做 lint",
        category="convention",
    )
    _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="部署走 GitHub Actions",
        category="decision",
    )

    resp = client.get(
        "/internal/memories", params={"userId": user_id, "category": "convention"}
    )
    payload = resp.json()
    assert payload["total"] == 1
    assert payload["memories"][0]["content"] == "用 ruff 做 lint"

    resp = client.get(
        "/internal/memories", params={"userId": user_id, "q": "GitHub"}
    )
    assert resp.json()["total"] == 1

    resp = client.get(
        "/internal/memories", params={"userId": user_id, "limit": 1, "offset": 0}
    )
    payload = resp.json()
    assert len(payload["memories"]) == 1
    assert payload["total"] == 2  # total 不受分页影响


def test_stats_matches_list_counts(client) -> None:
    """/stats 与列表口径一致，且不会被 /{id} 抢走。"""
    user_id = "u-api-stats"
    first = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="甲",
        category="fact",
    ).json()
    _create_memory(
        client,
        userId=user_id,
        scope="workspace",
        scopeId=_create_workspace(client, user_id, "统计工作区"),
        content="乙",
        category="decision",
    )
    client.delete(f"/internal/memories/{first['id']}", params={"userId": user_id})

    resp = client.get("/internal/memories/stats", params={"userId": user_id})
    assert resp.status_code == 200, resp.text
    stats = resp.json()
    assert stats["byStatus"] == {"active": 1, "revoked": 1}
    assert stats["byScope"] == {"user": 1, "workspace": 1}
    assert stats["byCategory"] == {"fact": 1, "decision": 1}
    assert stats["legacyAuto"] == 0

    listing = client.get("/internal/memories", params={"userId": user_id}).json()
    assert listing["total"] == stats["byStatus"].get("active", 0)


# ---------------------------------------------------------------- 候选确认


def test_create_candidate_is_not_in_default_list(client) -> None:
    """候选不生效：默认列表（active）看不到它，显式查 candidate 才有。"""
    user_id = "u-api-candidate"
    created = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="可能值得记住的偏好",
        status="candidate",
    ).json()
    assert created["status"] == "candidate"

    assert client.get("/internal/memories", params={"userId": user_id}).json()["total"] == 0
    pending = client.get(
        "/internal/memories", params={"userId": user_id, "status": "candidate"}
    ).json()
    assert pending["total"] == 1


def test_create_rejects_flow_status(client) -> None:
    """superseded/revoked/archived 是流转结果，不能作为创建时的初始状态。"""
    resp = _create_memory(
        client,
        userId="u-api-flow",
        scope="user",
        content="不该被允许",
        status="revoked",
    )
    assert resp.status_code == 400


def test_confirm_promotes_candidate(client) -> None:
    user_id = "u-api-confirm"
    created = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="确认后生效的偏好",
        status="candidate",
    ).json()

    resp = client.post(
        f"/internal/memories/{created['id']}/confirm", json={"userId": user_id}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "active"

    listing = client.get("/internal/memories", params={"userId": user_id}).json()
    assert listing["total"] == 1

    # 重复点确认不报错：用户只是点了两下，不该看到「不存在」
    again = client.post(
        f"/internal/memories/{created['id']}/confirm", json={"userId": user_id}
    )
    assert again.status_code == 200
    assert again.json()["status"] == "active"


def test_confirm_supersedes_existing_active(client) -> None:
    """确认候选时若已有同内容 active，以候选为准：旧行被取代，而不是报冲突。"""
    user_id = "u-api-confirm-conflict"
    candidate = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="统一用 pnpm",
        status="candidate",
    ).json()
    existing = _create_memory(
        client,
        userId=user_id,
        scope="user",
        content="统一用 pnpm",
        status="active",
    ).json()
    assert existing["id"] != candidate["id"]

    resp = client.post(
        f"/internal/memories/{candidate['id']}/confirm", json={"userId": user_id}
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"

    old = client.get(
        f"/internal/memories/{existing['id']}", params={"userId": user_id}
    ).json()
    assert old["status"] == "superseded"
    assert old["supersededBy"] == candidate["id"]

    active = client.get("/internal/memories", params={"userId": user_id}).json()
    assert active["total"] == 1
    assert active["memories"][0]["id"] == candidate["id"]


def test_confirm_other_user_is_404(client) -> None:
    created = _create_memory(
        client,
        userId="u-api-confirm-owner",
        scope="user",
        content="别人的候选",
        status="candidate",
    ).json()
    resp = client.post(
        f"/internal/memories/{created['id']}/confirm",
        json={"userId": "u-api-stranger"},
    )
    assert resp.status_code == 404

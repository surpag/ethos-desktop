"""记忆模式与注入预算的设置项（阶段 5）。

三条要锁住的契约：

1. **专用端点只改这两列**，不碰人格/模型/供应商；
2. **整份设置保存不会冲掉它**——这是最容易踩的坑：改个默认模型顺手把
   用户关掉的自动记忆又打开了，而界面上没有任何提示；
3. **非法值一律 400，不静默降级**。降级成 auto 的后果是「用户以为关了，
   实际每轮还在后台跑一次 Judge」，既花钱又不可见。
"""

from __future__ import annotations

USER = "u-mem-settings"


def _put_memory(client, **body):
    return client.put("/internal/user-settings/memory", json={"userId": USER, **body})


def test_defaults_before_any_change(client) -> None:
    """没设置过 = auto + 0（0 表示用内置默认预算）。"""
    resp = client.get("/internal/user-settings", params={"userId": USER})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["memoryMode"] == "auto"
    assert payload["memoryBudgetChars"] == 0


def test_save_mode_and_budget(client) -> None:
    resp = _put_memory(client, memoryMode="manual", memoryBudgetChars=1500)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"memoryMode": "manual", "memoryBudgetChars": 1500}

    read_back = client.get("/internal/user-settings", params={"userId": USER})
    assert read_back.json()["memoryMode"] == "manual"
    assert read_back.json()["memoryBudgetChars"] == 1500


def test_full_settings_save_preserves_memory_settings(client) -> None:
    """整份设置保存（改人格）不能把记忆设置冲回默认。"""
    assert _put_memory(client, memoryMode="off", memoryBudgetChars=2000).status_code == 200

    saved = client.put(
        "/internal/user-settings",
        json={
            "userId": USER,
            "personality": "简洁一点",
            "defaultModelId": "gpt-4o-mini",
            "timezone": "Asia/Shanghai",
            "providers": [],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["personality"] == "简洁一点"
    # 记忆设置原样保留
    assert saved.json()["memoryMode"] == "off"
    assert saved.json()["memoryBudgetChars"] == 2000


def test_invalid_mode_is_rejected(client) -> None:
    resp = _put_memory(client, memoryMode="everytime", memoryBudgetChars=0)
    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_memory_mode"
    # 报错不能顺手写入点什么
    read_back = client.get("/internal/user-settings", params={"userId": USER})
    assert read_back.json()["memoryMode"] != "everytime"


def test_budget_bounds(client) -> None:
    assert _put_memory(client, memoryMode="auto", memoryBudgetChars=100).status_code == 400
    assert _put_memory(client, memoryMode="auto", memoryBudgetChars=99999).status_code == 400
    assert _put_memory(client, memoryMode="auto", memoryBudgetChars=600).status_code == 200
    assert _put_memory(client, memoryMode="auto", memoryBudgetChars=6000).status_code == 200


def test_missing_user_id(client) -> None:
    resp = client.put(
        "/internal/user-settings/memory", json={"memoryMode": "auto"}
    )
    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_request"

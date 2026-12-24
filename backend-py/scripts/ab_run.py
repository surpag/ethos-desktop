"""跑一轮 A/B 任务：起后端 → 建工作区 → 发任务 → 等 trace 收尾 → 给导出命令。

## 为什么不用界面点

两组必须**只有"是否提供 `sandbox_grep`"这一个变量不同**。界面上手动操作时，
最容易漏的是"改完环境变量没重启后端"——旧进程还带着上一次的工具清单，于是 A 组
其实有工具、B 组其实没有，而两份数据看上去都正常。这个脚本每组都**新起一个后端
进程**并关掉上一个，环境不可能串。

## 为什么每组都换后端而不是换开关

`ToolRegistry` 在进程启动时按 `ETHOS_TOOLS_DISABLED` 组装一次工具清单。同进程内
改环境变量不会生效；两组用同一进程必然污染。

## 为什么用独立 data-dir

实验会产生会话、trace、工作区记录、沙箱审计。写进日常库的话，即使事后清理工作区，
这些记录仍会混进日常使用和后续的数据分析里。独立库里只复制**运行必需的配置**
（用户身份 / 供应商 / 自定义模型 / 供应商凭据），不复制历史会话与旧 trace。

密钥原样搬运（密文），全程不解密、不打印、不进命令行参数：脚本只输出行数。
密文是机器绑定的，所以实验库只能在本机用——这正好符合它的用途。

## 用法

    # 0) 配置核验（不消耗模型额度）
    python scripts/ab_run.py --both --health-only \
        --snapshot-a d:/agent/ab-shell-timeout/A \
        --snapshot-b d:/agent/ab-shell-timeout/B \
        --data-dir d:/agent/ab-shell-timeout/data \
        --seed-from "$env:APPDATA/ETHOS/edith-v2.db" \
        --model-id <模型id>

    # 0.5) 模型可用性检查（一次最小请求；失败会归类成 provider_quota_exhausted 等）
    python scripts/ab_run.py --probe-model \
        --data-dir d:/agent/ab-shell-timeout/data --model-id <模型id>

    # 1) 正式跑（A 组摘掉 sandbox_grep，并给单组设时长上限）
    python scripts/ab_run.py --both --max-seconds 2400 ...（其余同上，去掉 --health-only）

跑完后按脚本打印的命令导出指标。任务文本在 `TASK` 常量里，**两组共用同一份**。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
BACKEND_ROOT = HERE.parent
SRC = BACKEND_ROOT / "src"
#: 让脚本能直接查模型目录（`edith_backend.internal.models.catalog`）：模型 ID →
#: 供应商的对应关系以代码为准，不在脚本里复制一份，否则目录一改就悄悄对不上。
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

#: A/B 两组共用的任务文本。改这里等于换了实验条件——两组的 trace 就不再可比。
TASK = """请梳理项目中 Shell 命令超时参数的完整处理链路。

1. 找到 Shell 工具的超时参数定义及默认值、最小值、最大值。
2. 找到前台和后台命令分别如何处理超时参数。
3. 找到超时值校验、钳制和实际执行的位置。
4. 找到超时信息如何返回给调用方。
5. 检查新旧 Shell 工具入口是否存在处理逻辑不一致。

只做代码分析，不修改任何文件。结论必须附真实文件路径、函数名和关键代码位置；
没有找到的内容明确标注，不要推测。"""

TERMINAL_EVENTS = ("run.completed", "run.canceled", "run.error")

#: trace 的终态。`running` 不是终态——SSE 断了不等于库里的收尾写完了。
FINAL_STATUSES = {"ok", "error", "canceled"}

#: 复制到实验库的表：只覆盖"能跑起来"所需，不含历史会话 / 旧 trace / 约束 / MCP。
#: `user_agents` 必须带上：`permission_level` 决定工具可用性，缺了它会变成默认
#: `full`，两组都跟真实环境不一致。
SEED_TABLES = (
    "users",
    "user_agents",
    "user_custom_providers",
    "user_providers",
    "user_custom_models",
)


def _default_data_dir() -> Path:
    appdata = os.getenv("APPDATA")
    if appdata and (Path(appdata) / "ETHOS" / "edith-v2.db").is_file():
        return Path(appdata) / "ETHOS"
    explicit = os.getenv("ETHOS_DATA_DIR")
    if explicit:
        return Path(explicit)
    raise SystemExit("找不到数据目录：设置 ETHOS_DATA_DIR 或确认 %APPDATA%/ETHOS 存在")


def _post(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_healthy(base: str, timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
    raise SystemExit(f"后端在 {timeout:.0f}s 内没起来，看日志")


def _start_backend(port: int, log_path: Path, data_dir: Path, disabled: list[str]):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["ETHOS_DATA_DIR"] = str(data_dir)
    # 两组都关掉记忆的抽取与注入，且**同样关**：
    # - 注入关掉：user 级记忆里可能已经写着"这个仓库的 shell 超时在 XXX"，A 组先跑
    #   完抽出结论再注入 B 组，B 组就不是独立样本；
    # - 抽取关掉：别让 A 组的结论落库，也别在后台多花一次模型调用。
    # 两组条件一致，所以对"A vs B"的比较没有偏倚，只是结论限定了"无记忆"前提。
    env["EDITH_MEMORY_EXTRACTION_ENABLED"] = "0"
    env["EDITH_MEMORY_INJECT_ENABLED"] = "0"
    if disabled:
        env["ETHOS_TOOLS_DISABLED"] = ",".join(disabled)
    else:
        env.pop("ETHOS_TOOLS_DISABLED", None)
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "uvicorn", "edith_backend.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "info"],
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=str(BACKEND_ROOT),
    )
    return proc, log


def _verify_disabled(log_path: Path, disabled: list[str]) -> None:
    """确认开关真的生效了。

    静默失效是这类实验最贵的错误：A 组带着工具跑完，两份数据一样漂亮，结论却是
    假的。所以读后端启动日志，看到告警行才算数。
    """
    text = log_path.read_text(encoding="utf-8", errors="replace")
    if not disabled:
        if "tools_disabled names=" in text:
            raise SystemExit("B 组不该有 ETHOS_TOOLS_DISABLED，但日志里出现了摘除记录")
        return
    if "tools_disabled names=" not in text:
        raise SystemExit(
            f"没在日志里看到 tools_disabled（应摘除 {disabled}）：开关可能没生效，中止"
        )


def _db_path(data_dir: Path) -> Path:
    return data_dir / "edith-v2.db"


def _manifest(root: Path) -> tuple[int, str]:
    """(文件数, 清单摘要)。逐个文件算 SHA256，再对整份清单取一次摘要。

    逐文件而不是只算目录 mtime：从准备到真正开跑之间，文件的增删改都可能在
    mtime 上留下相同结果（尤其被 git checkout 覆盖时），内容才是事实。
    """
    entries: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        entries.append(
            f"{path.relative_to(root).as_posix()}\t{path.stat().st_size}\t{digest.hexdigest()}"
        )
    payload = "\n".join(entries).encode("utf-8")
    return len(entries), hashlib.sha256(payload).hexdigest()


def _agent_settings(db: Path, user_id: str) -> dict[str, str]:
    """影响工具可用性与注入内容的用户级配置。缺行时返回空串，不猜默认值。"""
    if not db.is_file():
        return {}
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT permission_level, memory_mode, default_model_id"
            " FROM user_agents WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return {}
    return {
        "permission_level": str(row[0]),
        "memory_mode": str(row[1]),
        "default_model_id": str(row[2]),
    }


def _recheck_snapshots(snapshots: dict[str, dict]) -> None:
    """每组启动前重算一遍清单，与开跑前的基线摘要比对。

    只在 `--both` 开头校验一次是不够的：A 组跑完到 B 组启动之间，快照可能被写过
    （Agent 违反"只分析不改文件"、外部编辑器保存、同步盘回写）。等到跑完再发现，
    唯一能做的就是丢掉这对样本——不如在 B 组启动前就拦下。
    """
    for label, info in snapshots.items():
        path = Path(info["path"])
        if not path.is_dir():
            raise SystemExit(f"启动 {label} 组前快照目录已消失：{path}")
        files, digest = _manifest(path)
        if files != info["files"] or digest != info["digest"]:
            raise SystemExit(
                f"启动 {label} 组前快照已变化"
                f"（{info['files']}→{files} 文件，{info['digest'][:12]}…→{digest[:12]}…）："
                "两组条件不再相同，中止"
            )
        print(f"  {label} 组快照复核通过：{files} 文件，摘要未变")


def _preflight(
    jobs: list[tuple[str, Path, list[str]]], data_dir: Path, model_id: str
) -> dict:
    """实验条件校验：不满足就**拒绝运行**，而不是跑完再解释。

    理由很直接：A/B 的价值全在"只有一个变量不同"。条件悄悄漂了（快照被改、A 组
    多摘了一个工具、两组用了不同库），跑出来的数据仍然漂亮，但结论是错的——这种
    错误没有任何后续步骤能纠正。所以这里是硬门槛，不是提示。

    返回的字典会写进 `ab-runs.json`，作为"这两份 trace 是在什么条件下产生的"的证明。
    """
    problems: list[str] = []
    snapshots: dict[str, dict] = {}
    for label, snapshot, _disabled in jobs:
        if not snapshot.is_dir():
            problems.append(f"{label} 组快照目录不存在：{snapshot}")
            continue
        files, digest = _manifest(snapshot)
        snapshots[label] = {
            "path": str(snapshot),
            "files": files,
            "digest": digest,
        }
        print(f"  {label} 组快照：{files} 文件，清单摘要 {digest[:16]}…")

    if len(jobs) == 2:
        digests = {v["digest"] for v in snapshots.values()}
        if len(digests) > 1:
            problems.append("A/B 快照内容不一致（逐文件 SHA256 清单摘要不同）")

        disabled_a, disabled_b = set(jobs[0][2]), set(jobs[1][2])
        only_in_a = disabled_a - disabled_b
        if only_in_a != {"sandbox_grep"}:
            problems.append(
                f"A 组摘除的工具必须恰好是 sandbox_grep，实际多了/换了：{sorted(only_in_a)}"
            )
        if disabled_b - disabled_a:
            problems.append(f"B 组不该摘除任何工具，实际：{sorted(disabled_b - disabled_a)}")

    note = "两组共用同一份实验库（同一 --data-dir）"
    print(f"  实验库：{data_dir}（{note}）")

    if problems:
        raise SystemExit("实验条件不成立，拒绝运行：\n  - " + "\n  - ".join(problems))

    return {
        "data_dir": str(data_dir),
        "model_id": model_id or "(用户默认)",
        "snapshots": snapshots,
        "tools_disabled": {label: sorted(disabled) for label, _s, disabled in jobs},
        # 记忆开关是脚本写死的同值，记下来是为了让报告能自证，而不是靠读代码。
        "memory": {
            "EDITH_MEMORY_EXTRACTION_ENABLED": "0",
            "EDITH_MEMORY_INJECT_ENABLED": "0",
            "note": "两组同值；关掉是为了让 B 组不受 A 组结论的影响",
        },
    }


#: 结果归类。失败原因决定"要不要重跑"：配额用尽重跑一百次也一样，而真任务失败
#: 值得看一眼 trace。只按 `status` 归成"失败"会把两者混成一种，导致对着配额问题
#: 反复重跑。
_OUTCOME_PATTERNS = (
    ("provider_quota_exhausted", ("Free quota exhausted", "insufficient_quota", "quota")),
    ("provider_auth_failed", ("Error code: 401", "invalid_api_key", "Unauthorized")),
    ("provider_key_missing", ("provider key not found",)),
    ("provider_forbidden", ("PermissionDeniedError", "Error code: 403")),
)


def _classify_outcome(
    status: str, event: str, log_path: Path, error_text: str = ""
) -> str:
    """把 trace 状态 + 异常原文折算成可执行的结论。

    **优先用库里的 `error_type` / `error_message`**：那里存的就是异常原文，结构化、
    不会随日志轮转消失，也便于日后回看；日志只作为补充（有些失败发生在写 trace
    之前，库里什么都没有）。

    `traces.end_reason` 在"模型调用阶段就失败"时是 NULL，光看它就分不清"配额用尽"
    和"任务逻辑出错"——这两件事的处置完全相反。
    """
    if event == "client-timeout":
        return "run_timeout"
    if status == "ok":
        return "ok"
    text = error_text
    if log_path.is_file():
        text += "\n" + log_path.read_text(encoding="utf-8", errors="replace")[-20000:]
    for outcome, needles in _OUTCOME_PATTERNS:
        if any(needle in text for needle in needles):
            return outcome
    return "run_error" if status in FINAL_STATUSES else "trace_not_final"


def _trace_row(db: Path, request_id: str) -> dict[str, Any]:
    """读一条 trace 的关键列。列不全时返回空，不猜。"""
    if not db.is_file():
        return {}
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT model_id, status, error_type, error_message, degraded, degradations"
            " FROM traces WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return dict(row) if row else {}


def _failed_models(log_path: Path) -> list[str]:
    """从日志里捡出"哪几个模型尝试过并失败"。

    模型有 fallback 链：请求的是 A，A 挂掉后会换 B（日志 `model call failed
    model=A attempt=1/2`）。`traces.model_id` 只记**请求**的模型，不含最终实际
    使用的那个。两组一旦一边 fallback 一边没有，就等于换了模型在比，结论作废。
    """
    if not log_path.is_file():
        return []
    text = log_path.read_text(encoding="utf-8", errors="replace")
    return sorted(set(re.findall(r"model call failed model=([^\s]+)", text)))


def _seed_config(target: Path, source: Path, user_id: str) -> dict[str, int]:
    """把最小配置集搬进实验库。只读源库，只写目标库，绝不回显字段值。

    必须先起一次后端：目标库的表结构由应用自己的迁移创建，手抄 DDL 迟早和真实
    结构分叉（例如新增列），而这类分叉要到某次运行报错才会暴露。
    """
    counts: dict[str, int] = {}
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target), timeout=15)
    try:
        for table in SEED_TABLES:
            cols = [row[1] for row in src.execute(f"PRAGMA table_info({table})")]
            if not cols:
                raise SystemExit(f"源库里没有表 {table}")
            if "user_id" in cols:
                rows = src.execute(
                    f"SELECT * FROM {table} WHERE user_id = ?", (user_id,)
                ).fetchall()
            else:
                rows = src.execute(f"SELECT * FROM {table}").fetchall()
            if not rows:
                counts[table] = 0
                continue
            marks = ",".join("?" * len(cols))
            dst.executemany(
                f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({marks})",
                rows,
            )
            counts[table] = len(rows)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return counts


def _provider_for_model(db: Path, user_id: str, model_id: str) -> str:
    """模型 → 供应商。顺序：内置目录 → 用户自定义模型 → 不给答案。

    必须查目录而不是按 ID 前缀猜：内置 ID 是点分层（`deepseek.v4.flash`、
    `qwen3.8-flash`），前缀和 provider 对不上（`qwen3.8-flash` 属于 `qwen`，
    `deepseek.v4.flash` 属于 `deepseek`）。猜错的表现是"密钥不存在"——
    而密钥其实在，白折腾一圈。
    """
    try:
        from edith_backend.internal.models import catalog

        for definition in catalog.model_definitions():
            if definition.id == model_id:
                return definition.provider_id
    except Exception:  # noqa: BLE001 - 目录导入失败时继续走库查
        pass

    if not db.is_file():
        return ""
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT provider_id FROM user_custom_models WHERE user_id = ? AND model_id = ?",
            (user_id, model_id),
        ).fetchone()
        if row:
            return str(row[0])
        if model_id:
            return ""
        row = conn.execute(
            "SELECT default_model_id FROM user_agents WHERE user_id = ?", (user_id,)
        ).fetchone()
        return _provider_for_model(db, user_id, str(row[0])) if row and row[0] else ""
    finally:
        conn.close()


def _check_credential(db: Path, user_id: str, model_id: str) -> tuple[str, bool]:
    """只用"有没有这一行"判断，不读密钥内容。

    这是对上次失败（`provider key not found`）的正面防守：那次花了两次模型调用才
    发现密钥缺失，而这件事一次 SELECT 就能查明。
    """
    provider = _provider_for_model(db, user_id, model_id)
    if not provider:
        return "", False
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT 1 FROM user_providers WHERE user_id = ? AND provider_id = ?",
            (user_id, provider),
        ).fetchone()
        return provider, row is not None
    finally:
        conn.close()


def _wait_trace_final(db: Path, request_id: str, timeout: float) -> str:
    """等 trace 落到终态，返回最后看到的状态。

    SSE 断开只说明这一路的流结束了；`status` / `end_reason` / 耗时是 run 收尾时
    异步写库的。固定等 3 秒是时间假设——库写入慢一点就不够，正常时又白等。这里
    改成轮询终态，超时才放弃并把现场留下（日志、trace 都不删）。
    """
    deadline = time.monotonic() + timeout
    last = "unknown"
    while time.monotonic() < deadline:
        if db.is_file():
            try:
                conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
                try:
                    row = conn.execute(
                        "SELECT status FROM traces WHERE request_id = ?", (request_id,)
                    ).fetchone()
                finally:
                    conn.close()
                if row:
                    last = str(row[0])
                    if last in FINAL_STATUSES:
                        return last
            except sqlite3.Error:
                pass
        time.sleep(0.5)
    return f"timeout:{last}"


def _create_workspace(base: str, user_id: str, name: str, snapshot: Path) -> str:
    # 名字必须唯一：实验库里会积累历次失败/试跑留下的工作区，重名会被服务端
    # 以 409 拒绝，而那时后端已经起来了、时间已经花了，运行器却直接崩掉。
    payload = {
        "userId": user_id,
        "name": f"{name}-{uuid.uuid4().hex[:6]}",
        "sourcePath": str(snapshot),
    }
    try:
        created = _post(f"{base}/internal/workspaces", payload)
    except urllib.error.HTTPError as exc:
        # 裸 traceback 只会落在 run.err 里，而人盯的是 run.log——曾经因为 409
        # 重名白等十分钟才发现"其实一步都没跑"。
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise SystemExit(f"创建工作区失败：HTTP {exc.code} {detail}") from exc
    return str(created["workspaceId"])


def _delete_workspace(base: str, user_id: str, workspace_id: str) -> None:
    req = urllib.request.Request(
        f"{base}/internal/workspaces/{workspace_id}?userId={user_id}", method="DELETE"
    )
    with urllib.request.urlopen(req, timeout=30):
        pass


def _run_task(
    base: str,
    user_id: str,
    session_id: str,
    workspace_id: str,
    model_id: str,
    request_id: str,
    max_seconds: int,
) -> tuple[str, float]:
    payload = {
        "requestId": request_id,
        "userId": user_id,
        "sessionId": session_id,
        "workspaceId": workspace_id,
        "message": TASK,
    }
    if model_id:
        payload["modelId"] = model_id
    return _stream(base, payload, max_seconds)


def _parse_sse_event(line: str) -> str:
    """从一行 SSE 里取出事件类型；取不到返回空串。

    本项目的序列化**只有 `data: {json}`，没有 `event:` 行**（见
    `webadapter/adapter.py::_sse_response`）。按标准 SSE 的 `event:` 解析会一行都
    匹配不上：既认不出终态事件，也让"时长上限"永远不触发——A 组会一路跑到 socket
    超时（7200 秒）才结束。这里两种写法都认，以 data 里的 `type` 为准。
    """
    line = line.strip()
    if line.startswith("event:"):
        return line.split(":", 1)[1].strip()
    if not line.startswith("data:"):
        return ""
    try:
        frame = json.loads(line[5:].strip())
    except ValueError:
        return ""
    return str(frame.get("type") or "") if isinstance(frame, dict) else ""


def _stream(base: str, payload: dict, max_seconds: int) -> tuple[str, float]:
    """发一条消息并读到流结束。返回值是**事件视角**的结果，不是任务结论。

    流结束有三种形态：收到终态事件、连接被对端关掉（无终态事件）、本地超时。
    三者都不等于"任务结束"——最终结论一律以库里 trace 的终态为准，见 `_one` 的
    finally。这里只负责如实报告流是怎么结束的。
    """
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/internal/gateway/messages:stream",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    started = time.monotonic()
    seen: set[str] = set()
    with urllib.request.urlopen(req, timeout=7200) as resp:
        for raw in resp:
            event = _parse_sse_event(raw.decode("utf-8", errors="replace"))
            if event and event not in seen:
                seen.add(event)
                print(f"  event: {event}")
            if event in TERMINAL_EVENTS:
                return event, time.monotonic() - started
            # 上限是给"原地打转"设的止损：反复 grep 同一处在这个任务里几乎一定
            # 是没收敛，而不是在靠近答案。超时不代表任务失败，只是要人看一眼。
            # 放在"认不出事件类型"的分支之外：空行、心跳也要能触发止损。
            if max_seconds and time.monotonic() - started > max_seconds:
                return "client-timeout", time.monotonic() - started
    return "no-terminal-event", time.monotonic() - started


#: 探活用的最小请求：只要求两个字符、明确禁止调工具，目的是花最少的 token 验证
#: "这个模型此刻能不能真的推理"，而不是验证 Agent 能力。
PROBE_MESSAGE = "只回复 OK 两个字符，不要调用任何工具，不要输出其它内容。"


def _probe_model(
    port: int, data_dir: Path, out_dir: Path, user_id: str, model_id: str,
    seed_from: Path | None,
) -> int:
    """模型可用性检查：凭据 → 映射 → 最小请求 → 归类失败原因。

    这四步分开做，因为"密钥存在"和"账户能用"是两件事——2026-12-12 的 403 就是
    密钥在位、额度为零。合成一步的话，失败时只知道"模型不可用"，不知道该找谁。
    """
    log_path = out_dir / "backend-probe.log"
    proc, log = _start_backend(port, log_path, data_dir, [])
    base = f"http://127.0.0.1:{port}"
    request_id = str(uuid.uuid4())
    try:
        _wait_healthy(base)
        if seed_from is not None:
            counts = _seed_config(_db_path(data_dir), seed_from, user_id)
            print("  配置已就绪：" + ", ".join(f"{k}={v}" for k, v in counts.items()))
        provider, present = _check_credential(_db_path(data_dir), user_id, model_id)
        print(f"  [1/3] 凭据存在：{'✓' if present else '✗'} provider={provider or '未解析'}")
        print(f"  [2/3] 模型映射：{'✓' if provider else '✗'} {model_id or '(默认)'} → {provider or '未解析'}")
        if not present:
            print("  [3/3] 最小请求：跳过（没有密钥，必然失败）")
            return 2

        session_id = str(uuid.uuid4())
        payload = {
            "requestId": request_id,
            "userId": user_id,
            "sessionId": session_id,
            "message": PROBE_MESSAGE,
        }
        if model_id:
            payload["modelId"] = model_id
        try:
            event, elapsed = _stream(base, payload, max_seconds=180)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            print(f"  [3/3] 最小请求：✗ 被拒 HTTP {exc.code} {detail}")
            return 2
        status = _wait_trace_final(_db_path(data_dir), request_id, timeout=90)
        row = _trace_row(_db_path(data_dir), request_id)
        error_text = f"{row.get('error_type') or ''} {row.get('error_message') or ''}"
        outcome = _classify_outcome(status, event, log_path, error_text)
        mark = "✓" if outcome == "ok" else "✗"
        print(f"  [3/3] 最小请求：{mark} {outcome}（trace={status}，流={event}，{elapsed:.1f}s）")
        return 0 if outcome == "ok" else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def _one(
    label: str,
    snapshot: Path,
    disabled: list[str],
    port: int,
    data_dir: Path,
    out_dir: Path,
    user_id: str,
    model_id: str,
    seed_from: Path | None,
    max_seconds: int,
    conditions: dict,
    health_only: bool = False,
) -> dict:
    print(f"\n=== {label} 组：{snapshot.name}（摘除={disabled or '无'}）===")
    # 每组启动前都复核一次（不只在 --both 开头）：A 组运行期间若是改动了快照，
    # B 组就落在一个不同的初始状态上，而这在跑完之后已经无法补救。
    _recheck_snapshots(conditions.get("snapshots") or {})
    log_path = out_dir / f"backend-{label}.log"
    proc, log = _start_backend(port, log_path, data_dir, disabled)
    base = f"http://127.0.0.1:{port}"
    request_id = str(uuid.uuid4())
    result: dict = {
        "label": label,
        "user_id": user_id,
        "model_id": model_id,
        "request_id": request_id,
        "disabled": list(disabled),
    }
    # 请求被网关拒掉（400）时根本不会有 trace 行，别为它白等 90 秒。
    run_started = False
    try:
        _wait_healthy(base)
        _verify_disabled(log_path, disabled)
        print("  后端可用，工具开关状态正确")

        if seed_from is not None:
            counts = _seed_config(_db_path(data_dir), seed_from, user_id)
            print("  配置已就绪：" + ", ".join(f"{k}={v}" for k, v in counts.items()))
            if counts.get("users", 0) == 0:
                raise SystemExit(f"源库里没有用户 {user_id}，实验库跑不起来")

        provider, present = _check_credential(_db_path(data_dir), user_id, model_id)
        print(f"  凭据检查：provider={provider or '未解析'} key={'present' if present else 'MISSING'}")
        if not present:
            raise SystemExit(
                f"provider {provider or model_id} 在实验库中没有密钥，模型调用必然 403；先补配置"
            )
        result["provider"] = provider
        # 记下真正影响工具可用性的用户级配置：两组必须在这些值上也一致，
        # 否则"只差一个工具"这个前提就不成立（例如 permission_level 不同）。
        settings = _agent_settings(_db_path(data_dir), user_id)
        print(
            "  用户配置："
            + ", ".join(f"{k}={v or '(空)'}" for k, v in settings.items())
        )
        result["settings"] = settings

        if health_only:
            workspace_id = _create_workspace(base, user_id, f"AB-{label}-health", snapshot)
            print(f"  工作区联接可用：{workspace_id}")
            _delete_workspace(base, user_id, workspace_id)
            print("  已删除（联接型只摘联接，快照目录不动）")
            result["checked"] = True
            return result

        workspace_id = _create_workspace(base, user_id, f"AB-{label}-shell-timeout", snapshot)
        print(f"  workspace: {workspace_id}")
        session_id = str(uuid.uuid4())
        result.update(workspace_id=workspace_id, session_id=session_id)
        run_started = True
        try:
            event, elapsed = _run_task(
                base, user_id, session_id, workspace_id, model_id, request_id, max_seconds
            )
        except urllib.error.HTTPError as exc:  # 鉴权/凭据/参数问题：直接报原文
            run_started = False
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise SystemExit(f"{label} 组请求被拒：HTTP {exc.code} {detail}") from exc
        print(f"  结束：{event}，{elapsed:.0f}s")
        result.update(event=event, elapsed_s=round(elapsed, 1))
        return result
    finally:
        if not health_only and run_started:
            # **不论 SSE 有没有发 terminal event**，都以库里的终态为准：
            # 连接正常断开、事件漏收、或客户端先超时退出，这几种情况下"流结束了"
            # 与"任务结束了"不是一回事，只有 `traces.status` 能回答后者。
            status = _wait_trace_final(_db_path(data_dir), request_id, timeout=90)
            row = _trace_row(_db_path(data_dir), request_id)
            error_text = f"{row.get('error_type') or ''} {row.get('error_message') or ''}"
            outcome = _classify_outcome(status, result.get("event", ""), log_path, error_text)
            failed = _failed_models(log_path)
            # 记录"请求的模型"与"实际失败的模型"：有失败就说明发生了 fallback，
            # 真正跑这轮的模型不再是请求的那个。两组若要可比，fallback 情况必须一致。
            print(f"  trace 状态：{status}（{outcome}）")
            if failed:
                print(f"  模型 fallback：失败过 {failed}（实际使用的模型可能已不同）")
            result.update(
                trace_status=status,
                outcome=outcome,
                requested_model=row.get("model_id") or model_id,
                failed_models=failed,
                model_fallback=bool(failed),
                degraded=row.get("degraded"),
            )
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A/B 任务运行器")
    parser.add_argument("--label", default="A", help="A 或 B")
    parser.add_argument("--snapshot", help="该组的工作区快照目录")
    parser.add_argument("--both", action="store_true", help="两组连跑")
    parser.add_argument("--snapshot-a", help="--both 时的 A 组快照")
    parser.add_argument("--snapshot-b", help="--both 时的 B 组快照")
    parser.add_argument("--disable", action="append", default=[], help="A 组要摘掉的工具名")
    parser.add_argument("--port", type=int, default=8791)
    #: 必须用**已有模型凭据**的用户：模型 provider key 是按 user 存的，随便造一个
    #: userId 会在第一次 LLM 调用就被拒（provider key not found），trace 只留一条
    #: status=error 的空壳。默认取桌面版的内置用户。
    parser.add_argument("--user-id", default="local-user")
    #: 显式指定模型：不指定时走用户的默认模型，而默认模型未必配了密钥
    #: （本机默认是 minimax，但 `user_providers` 里只有 deepseek/qwen 等）。
    parser.add_argument("--model-id", default="", help="留空则用用户默认模型")
    parser.add_argument(
        "--data-dir",
        help="实验库目录。**强烈建议指向独立目录**：写进日常库会混入会话/trace/工作区记录",
    )
    parser.add_argument("--seed-from", help="从哪个库复制最小配置（只读该库）")
    parser.add_argument(
        "--max-seconds",
        type=int,
        default=2400,
        help="单组任务时长上限（秒），0 表示不限。默认 2400s≈40min",
    )
    parser.add_argument("--out-dir", default=".", help="日志与大结果 JSON 的落点")
    parser.add_argument(
        "--health-only",
        action="store_true",
        help="只做配置核验：起后端、搬配置、查凭据、试建工作区，不发任务（不花模型额度）",
    )
    parser.add_argument(
        "--probe-model",
        action="store_true",
        help="模型可用性检查：凭据/映射/最小请求三步，按失败原因归类后退出",
    )
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else _default_data_dir()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    seed_from = Path(args.seed_from) if args.seed_from else None
    if seed_from is not None:
        if not seed_from.is_file():
            raise SystemExit(f"--seed-from 指向的库不存在：{seed_from}")
        if _db_path(data_dir).resolve() == seed_from.resolve():
            # 从日常库搬到日常库自己：既没隔离，`INSERT OR REPLACE` 还会改写生产数据。
            raise SystemExit("--data-dir 与 --seed-from 是同一个库：实验必须用独立目录")

    if args.probe_model:
        return _probe_model(
            args.port, data_dir, out_dir, args.user_id, args.model_id, seed_from
        )

    jobs: list[tuple[str, Path, list[str]]] = []
    if args.both:
        if not args.snapshot_a or not args.snapshot_b:
            raise SystemExit("--both 需要 --snapshot-a 与 --snapshot-b")
        jobs.append(("A", Path(args.snapshot_a), args.disable or ["sandbox_grep"]))
        jobs.append(("B", Path(args.snapshot_b), []))
    else:
        if not args.snapshot:
            raise SystemExit("需要 --snapshot")
        jobs.append((args.label, Path(args.snapshot), args.disable))

    # 硬门槛：条件不成立就一行都不跑（见 `_preflight` 的说明）。
    print("\n=== 实验条件校验 ===")
    conditions = _preflight(jobs, data_dir, args.model_id)
    print("  工具配置：" + " / ".join(
        f"{k}={v or '无摘除'}" for k, v in conditions["tools_disabled"].items()
    ))

    results = []
    for label, snapshot, disabled in jobs:
        results.append(
            _one(
                label, snapshot, disabled, args.port, data_dir, out_dir, args.user_id,
                args.model_id, seed_from, args.max_seconds, conditions, args.health_only,
            )
        )
        seed_from = None  # 只搬一次；第二组复用同一份库

    if len(results) == 2:
        # 两组跑在同一个库、同一个用户上，用户级配置必须逐字段相同——不同就说明
        # 中途有东西改过库（例如界面里调了权限），那两份 trace 不可比。
        left, right = results[0].get("settings", {}), results[1].get("settings", {})
        if left != right:
            raise SystemExit(
                f"两组的用户级配置不一致，样本不可比：A={left} B={right}"
            )
        conditions["user_settings"] = left

        # 实际使用的模型：请求相同的 ID 不代表真的用了它。一组发生 fallback、
        # 另一组没有，就是"两个模型各跑一次"，耗时与工具选择都不可比。
        models = [r.get("requested_model") for r in results]
        fallbacks = [r.get("model_fallback") for r in results]
        conditions["models"] = {
            "requested": models,
            "failed_models": [r.get("failed_models") for r in results],
            "fallback_used": fallbacks,
            # 这里记录"是否可比"而不是直接中止：数据已经花掉了，中止只会让人重新
            # 跑一遍还不一定记得为什么。把结论钉在报告里更有用。
            "comparable": len(set(models)) == 1 and len(set(map(str, fallbacks))) == 1,
        }
        if not conditions["models"]["comparable"]:
            print(
                "\n⚠ 两组的模型使用情况不同（见 conditions.models）："
                "实际调用的模型可能不是同一个，耗时与工具选择不可直接比较。"
            )

    out_file = out_dir / "ab-runs.json"
    out_file.write_text(
        json.dumps({"conditions": conditions, "runs": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n已写入 {out_file}（含实验条件证明）")
    if args.health_only:
        print("\n配置核验通过：开关、配置、密钥、工作区联接都可用，未消耗模型额度。")
        return 0

    print("\n导出指标：")
    for item in results:
        print(
            f"  python scripts/trace_metrics.py --db {_db_path(data_dir)} "
            f"--session {item['session_id']} --label {item['label']} -o ab-{item['label']}.json"
        )
    print(
        f"  python scripts/trace_metrics.py --compare ab-A.json ab-B.json -o ab-report.md"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

# 工作区根：从「绑定用户目录」收敛为「托管目录」

> 本文取代 `workspace-local-root-p0-preplan.md` 与 `p0-2-*` 系列（它们描述的
> 「给已有工作区绑定本地目录」能力**已移除**，留作历史记录）。

## 1. 现在的模型

**每个工作区就是一个目录**：`<data_root>/workspace-volumes/{id}`。

- 上传文件 = 直接把字节写进这个目录（`workspace.volume_backend.write_files`）；
- Agent 的文件工具 / Shell / Git 通过 `/home/user/workspace/{id}` 映射到同一个目录
  （沙箱树里的 `{root}/workspace` 联接指向 `workspace-volumes`）；
- 面板直读真实路径，读不到就是空 / 404，**不回落**到别处。

没有第二份副本，没有"上传完再同步进沙箱"，也没有第二个根。

## 2. 为什么移除「绑定」

绑定是云端时代的补丁：工作区文件在远端卷里，用户想用本机目录就得把两者接起来，
于是有了白名单、前缀探测、存量合并、五种绑定状态（`UNBOUND` / `BOUND_READY` /
`BOUND_MISSING` / `BOUND_DENIED` / `BOUND_OFFLINE`）。桌面版的沙箱本来就是本机目录，
这套机器只剩下成本：

| 遗留物 | 为什么必须删 |
| --- | --- |
| `POST /internal/workspaces/{id}/bind-local-root` | 让"工作区根"变成运行期可变状态，所有读路径都要处理"还没绑定/绑定失效" |
| `EDITH_WORKSPACE_LOCAL_ROOTS` 白名单 | 多租户防线（限制云端进程能碰哪些目录），桌面端无从配置也拦不住什么 |
| `local_root_prefix` | 为「选文件夹上传后补绑定」发明的虚拟层映射，新模型下不存在 |
| `merge.py`（存量合并） | 绑定才需要的"把旧副本搬过来" |
| E2B 403 `volume_not_enabled` 分支 | 云端卷的失败模式，桌面端不可能出现（死代码） |

## 3. 状态只剩"目录能不能用"

```python
class WorkspaceRootState(str, Enum):
    READY = "ready"              # 存在且可列举
    NOT_CREATED = "not_created"  # 还不存在 → 执行链按需创建（新工作区的正常状态）
    NOT_DIRECTORY = "not_directory"
    DENIED = "denied"
    OFFLINE = "offline"
```

`executable` 只对 `READY` / `NOT_CREATED` 为真。异常态**绝不换一个目录继续跑**——
目录名只是个字符串，内容错了没人会发现。

`NOT_CREATED` 必须可执行：把它当失败，新工作区永远建不出来。

## 4. 路径解析的唯一性与一处容易踩的坑

`default_volume_root()` 每次调用时解析（`EDITH_WORKSPACE_VOLUME_DIR` → 否则
`data_root()/workspace-volumes`）。两处使用它：`LocalVolumeBackend.dir_of()` 与
`context.workspace_root_dir()`。

**不能在 import 时算成模块常量**：测试与"切换数据目录"都会拿到旧值，症状是
「面板看不到 Agent 刚写的文件」。也不能用相对路径：桌面端 sidecar 的 cwd 是安装目录。

## 5. 上传

`POST /internal/workspaces/{id}/files`（multipart，文件名即相对路径）：

- 直接写盘，父目录按需创建；
- 单文件 ≤50MB、单次 ≤200MB（沿用浏览器上传的限制，与写盘能力无关）；
- 失败只可能是磁盘/权限问题 → `507 workspace_write_failed`，原样带原因；
- 响应带 `root`，便于排查"到底写到哪了"。

## 6. 移除带来的行为变化

| 场景 | 旧行为 | 新行为 |
| --- | --- | --- |
| 工作区目录被删除后打开面板 | 未绑定：回落沙箱（会重建）；绑定：409 | 空列表（读操作不再有副作用） |
| 面板读一个不存在的文件 | 绑定：404；未绑定：回落沙箱 | 一律 404 |
| 创建工作区 | 可选 `localRoot` 指向任意目录 | 只给名字，目录由后端分配 |
| 想编辑本机已有项目 | 绑定该目录 | 把文件上传进工作区（后续可做 Git clone） |

## 7. 相关代码

| 层 | 位置 |
| --- | --- |
| 根路径与探测 | `internal/workspace/context.py` |
| 目录读写 | `internal/workspace/volume_backend.py` |
| 服务门面 | `internal/workspace/volume_service.py` |
| HTTP | `internal/workspace/http.py`（上传 / 创建 / 删除） |
| 沙箱侧 | `internal/sandbox/local.py`（`_contextual_workspace_dir` 只有一种落点） |
| 前端 | `components/chat/workspace-switcher.tsx`、`app/api/workspaces/**` |

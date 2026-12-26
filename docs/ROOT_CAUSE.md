# 为什么同步来的对话会“损坏” —— 根因分析与规避

> 本文所有结论来自对 WorkBuddy 安装目录 `resources/app.asar` 的只读解包与检索（`tools/asar_tool.py`），
> 以及在真实数据副本上的复现。仓库**不包含**任何官方源码，只描述行为与错误码。

## 1. 背景：WorkBuddy 如何读取一个会话

一次点开侧边栏会话，客户端大致做三件事：

1. **数据库行可见性**（SQLite `workbuddy.db` → `sessions` 表）：侧边栏只显示
   `user_id = 当前登录 uid`、`transport != 'cloud'`、`deleted_at IS NULL`、
   `project_id / buddy_snapshot_id / buddy_binding_json` 为空、且不是 quickask 的会话。
2. **定位工作目录**：取 `sessions.cwd`，若目录不存在，前端会**静默忽略**这个会话（不弹错误，表现就是“点不开”）。
3. **加载正文**：到 `<configDir>/projects/<compress(realpath(cwd)) 或 原始 cwd>/<sid>.jsonl` 读取 JSONL，
   从末尾记录沿 `parentId` 回溯重建模型上下文（`walkBranch(tip)`），并校验工具调用配对。

`compressWorkspacePathName` 的规则：`[/\\:]` → `-`、去首尾/合并连续的 `-`；超过 255 字节时截断为 180 字节 + `-` + `djb2Base36` 哈希。
路径键既可能是 `realpath` 之后的结果（Node `realpath` 保留输入盘符大小写），也可能是旧版直接使用原始 `cwd` 字符串——
所以同一个会话的正文可能出现在**两个不同的项目目录**下。

## 2. 六类根因与错误码

| # | 触发条件 | 客户端表现 / 错误码 | 证据（行为） | 本软件的对策（代码位置） |
|---|---|---|---|---|
| 1 | `sessions.cwd` 在本机不存在 | 点会话无反应 | 渲染层静默忽略 `SESSION_CWD_UNAVAILABLE`（4011） | `sync_engine._resolve_effective_cwd`：优先 `space.create_folder_path` / `primary_folder_path`，否则 `~/WorkBuddy/_recovered_workspaces/session-<sid8>`；新 `cwd` 写回四端 |
| 2 | 两个实例各自续聊同一会话，产生**分叉**：两条新分支挂同一个旧 `parentId` | 历史加载失败（4010）或模型“失忆” | 健康文件从 tip 沿 `parentId` 回溯可达 100% 链节点；分叉后只覆盖一条链 | `jsonl_merge.merge_transcripts`：按 `conversationRequestId` 分轮次 → 块内按 id 去重择优 → 其他分支记录按 parentId 插入 → 按最早时间排序 → **全局重建单链**（每个链节点 `parentId=上一个链节点 id`，压缩节点保留 `logicalParentId`） |
| 3 | 直接拷贝 JSONL 留下半行、重复 `id`、工具调用不配对/重复 | 11148 / 11149 / 10009 | `validate_transcript_text` 能稳定复现这些错误 | 写前 `validate_transcript_text`：JSON 合法、无重复 id、`function_call` 的 `callId` 唯一且被 `function_call_result` 配对、`parentId` 前向不悬空、tip 回溯 100% 覆盖；**不通过则返回 `None` 拒绝覆盖** |
| 4 | 直接复制 `workbuddy.db`（漏 `-wal`/`-shm`，或复制到写入中的中间态） | 数据库损坏 / 会话缺失 | 客户端使用 WAL 模式 | 读端 `db_util.snapshot_db` 用 SQLite 在线 `backup()` API；写端 `write_tx` 使用 `BEGIN IMMEDIATE` 事务；每次写库前再 `snapshot_db` 备份（保留最近 20 次） |
| 5 | 目标会话正被另一实例写入时被覆盖 | `4013 SESSION_WRITER_BUSY` | 客户端对同一会话有写者占用检测 | `_is_target_session_busy`：目标 `status∈{working,running,streaming,pending}` 或正文 4 秒内被写入 → 本轮跳过并延后 |
| 6 | 跨品牌照搬模型 ID / `context_window` 不匹配 | `11136 无该模型权限` | 国内版与国际版模型目录交集很小（实测 CN 57→65 个、AI 42 个，同 ID 仅约 12 个） | `model_map.resolve_model_for_target`：同 ID 保留 → 别名/`relatedModels` → 同族 → 目标默认；`context_window` 同步修正 |

补充的“隐性损坏”来源：

- **`user_id` 不匹配**：同步来的行仍是旧账号 `user_id`，在当前账号侧边栏不可见（看起来“没同步过来”）。`db_util.build_session_row_for_target` 强制 `user_id=目标 uid`、`transport='local'`，并清空 `project_id / buddy_snapshot_id / buddy_binding_json / agent_dirty*`。
- **旧副本遮蔽新内容**：同一 `<sid>.jsonl` 同时存在于两个项目目录且内容不同。`_locate_session_transcripts` 同时按 canonical key、legacy 原始 `cwd` key、`.acp-session.json` 的 `acpSessionId` 别名、以及扫描全部项目目录来定位，写入时镜像到所有已有副本目录，体检项 `stale_copies` 也会报告。
- **链节点误判**：真实活跃会话里 `acp-terminal-state`、`context-usage` 等记录带有独立 `parentId`，若把它们当作链节点会误报断链。`jsonl_merge.is_chain_node` 只认 `message / reasoning / function_call / function_call_result` 四类。

## 3. 开源整理时发现并修复的一个新问题：跨品牌镜像导致模型漂移

用合成夹具（`tests/test_synthetic.py`）做多轮同步时发现：

1. **克隆实例读不到模型目录**：`load_model_catalog(clone)` 为空（克隆刚建立时没有 `storage/user-<uid>-personal/scoped/.../wb-product-config.json`），导致跨品牌映射被静默跳过，克隆直接把另一品牌的模型 ID 抄了过来。
   **修复**：`SyncEngine._sync_sessions_inner` 为每个实例预计算模型目录，克隆缺失时借用同品牌原版的目录，并显式传给 `remap_session_model_fields(..., catalog=...)`。
2. **镜像副本回写覆盖原账号模型**：当 `updated_at` 相同时，参考行（`ref_pk`）可能选中另一品牌的镜像副本，于是“被映射过的模型”又被映射回去，把原账号会话自己的模型改掉（例如 AI 原版的 `ai-only` 模型被改成默认模型，克隆与原版模型不一致）。
   **修复**：若目标已有合法模型、且参考行来自另一品牌但**并不比目标更新**，则保留目标原有 `model` / `context_window`；只有对方确实更新（真的在那边续做过）才跟随。
   测试断言：四端模型稳定、重复同步 `sessions_written == 0`（零漂移）。

## 4. 如何自行验证

```powershell
python tests\test_synthetic.py   # 纯合成：分叉合并、校验拒绝、四端互通、模型映射、Skills、体检修复
python tests\test_core.py        # 真实数据副本：真实正文严格校验 + 分叉合并 + 四端模拟 + 修复
python app_src\main.py --verify  # 对四个真实实例做只读体检（不改任何文件）
```

体检会输出每类问题的计数：`cwd_missing` / `transcript_missing` / `transcript_invalid` / `stale_copies` / `uid_mismatch` / `space_orphan`；
在「对话体检与修复」页签可对历史遗留的损坏会话执行备份优先的修复（损坏行完整保留在备份里）。

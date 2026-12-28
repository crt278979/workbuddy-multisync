# 调研笔记（2026-12）

> 本文记录实现前的调研结论与依据，便于后来者复核。所有对官方客户端的研究均为**只读**，仓库不包含官方源码。

## 1. GitHub 高星参考项目

调研时通过 shields.io 实查 star 数（数值为当时近似值）：

| 项目 | Star | 做法 | 对本项目的启发 |
|---|---|---|---|
| [huiyadanli/RevokeMsgPatcher](https://github.com/huiyadanli/RevokeMsgPatcher) | ~40k | 定位并修改微信的互斥体/多实例检测（二进制补丁） | 先确认 WorkBuddy 是否**原生支持多实例**。实测它原生识别 `WORKBUDDY_CONFIG_DIR` 等环境变量，因此不需要也不应该 patch 原版 exe |
| [sandboxie-plus/Sandboxie](https://github.com/sandboxie-plus/Sandboxie) | ~20k | 文件系统/注册表沙箱、快照与隔离 | 采用“一致性快照 + 隔离配置目录 + 写前备份 + 原子替换”的同步模型 |
| [zetaloop/BetterWX](https://github.com/zetaloop/BetterWX) | ~1.4k | 多账号共存、数据目录隔离的工程化实现 | 独立数据目录、独立深链协议、独立实例号，避免与原版抢单实例锁与登录回调 |

**结论**：WorkBuddy（Electron）原生提供了完整的实例隔离环境变量，采用环境变量注入 + 目录隔离是最稳、最安全、且不修改原版文件的方案。

## 2. 客户端行为确认（由 app.asar 只读检索得到）

### 2.1 实例隔离

- `WORKBUDDY_CONFIG_DIR`、`CODEBUDDY_CONFIG_DIR`：配置目录（`workbuddy.db`、`projects/`、`skills/` 等）。
- `WORKBUDDY_USER_DATA_DIR`：Chromium `userData` 目录（默认 `<configDir>/app`），`app.requestSingleInstanceLock()` 以它为键。
- `WORKBUDDY_INSTANCE_NUMBER`：实例编号（窗口标题 `[2]`、深链后缀）。
- `WORKBUDDY_DEEPLINK_SCHEMES`：实例可响应的深链协议（分身用 `workbuddy2` / `workbuddyai2`，避免截获原版的 `workbuddy://` 登录回调）。

### 2.2 安装布局

- 国际版：`D:\workbuddy-ai\WorkBuddyAI\versions\<ver>\WorkBuddyAI-app.exe`（进程名 `WorkBuddyAI-app.exe`）。
- 国内版：5.11.x 为 `D:\workbuddy\WorkBuddy.exe`（进程名 `WorkBuddy.exe`）；5.13.2 自动更新后变为 `D:\workbuddy\versions\5.13.2\WorkBuddy-app.exe`（进程名 `WorkBuddy-app.exe`），根目录 `WorkBuddy.exe` 变为启动桩。
- 因此 `profiles.py` 同时支持两种布局（`_pick_versioned_exe` 取最高版本），进程枚举同时包含四种进程名。

### 2.3 登录凭证（5.12.x 与 5.13.x 不同！）

- **CN 5.13.x**：`resolveDaemonAuthFilePath(env)` = `join(env.WORKBUDDY_CONFIG_DIR || 默认配置目录, "auth", "<authId>.info")` → 每个 configDir 一份；旧全局路径只在目标缺失时一次性迁移，写 `.migrated` 标记（`result=copied/none/logged-out`）。旧版（≤5.12）使用 `%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\<authId>.info`。
- **AI 5.12.4**：`FileAuthenticationStorage.getAuthSavePath()` = `join(filePathService.sharedDataPath, "auth", "<authId>.info")`，其中 `FilePathServiceImpl.basePath = os.homedir()/AppData/Local/CodeBuddyExtension`、`sharedDataPath = basePath/Data/Public` → 即 `<homedir>/AppData/Local/CodeBuddyExtension/Data/Public/auth/<authId>.info`。`os.homedir()` 在 Windows 上读 `USERPROFILE`，因此给国际分身设置独立 `USERPROFILE` 即可让它拥有独立凭证文件。
- `.info` 为明文 JSON：`account`（uid/uin/email、`$wbEncrypted` 昵称信封）、`auth`（`$wbEncrypted` 的 access/refresh token、`expiresAt`、`refreshExpiresAt`、`sessionState`、`domain`）、`accounts`/`allAccounts`（历史账号资料，无 token）。信封 `keyId` 由 `<configDir>/keyblob` 中的设备密钥解开；`keyblob` 不随账号切换变化。
- 登出：写 `<authFile>.logged-out`（内容为时间戳/随机标记）以及诊断用 `<authFile>.logout-origin.json`；登录成功会 retire 该标记并重写 `.info`。
- 启动时 `FileAuthenticationStorage.restore()` 读 `.info` → `Restored auth session from file, userId: <uid>`；`FileAuthenticationStorage` 有文件监视器，外部原子替换 `.info` 会热加载（`External change applied to session`），token 刷新后会回写 `.info`（文件大小可能变化）。
- 结论：早期版本在分身里登录新账号会把原版顶到新账号，根因是（a）AI 5.12.4 两实例共享同一全局凭证；（b）旧同步逻辑还主动在实例间镜像凭证。v1.1.0 起：默认不再镜像；AI 分身改用独立 `USERPROFILE`（`<clone>\home`，共享目录用 junction 链回真实目录）；CN 5.13.x 天然按配置目录隔离。

### 2.4 数据库与可见性

`workbuddy.db`（WAL 模式）关键表：`sessions`、`session_usage`、`spaces`、`local_skills`、`skill_sync_meta`。

侧边栏可见条件：`user_id == 当前 uid`、`transport != 'cloud'`、`deleted_at IS NULL`、`project_id` / `buddy_snapshot_id` / `buddy_binding_json` 为空、非 quickask。

官方安装/合并会话时会按白名单复制元数据列并强制目标 `userId`、`transport='local'`、`deletedAt=null`；合并时按较新的 `updated_at` 更新。

### 2.5 对话正文（JSONL）

- 路径：`projects/<compress(realpath(cwd)) 或 原始 cwd>/<sid>.jsonl`，同名子目录存子代理与工具结果，另有 `<sid>.acp-session.json`（`acpSessionId` 别名）与 `<sid>.file-rollback.ndjson`。
- 记录类型：`message`（user/assistant）、`reasoning`、`function_call`、`function_call_result` 构成**单链 `parentId`**；`session-meta`、`ai-title`、`file-history-snapshot`、`acp-terminal-state`、`context-usage` 不在主链上。
- 实测健康文件：从末尾 tip 沿 `parentId` 回溯可达 100% 的链节点（例：CN 46/46、AI 551/551）。
- 轮次按 `providerData.conversationRequestId` 分组；真实用户消息需排除 `skipRun/isMeta/isCompactInternal/compactType/teammateMessage`。
- 压缩（compact）后的会话会出现只有 `logicalParentId` 没有 `parentId` 的节点，校验器对这类文件只检查无环与前向链接。

### 2.6 错误码

| 错误码 | 含义 | 触发条件 |
|---|---|---|
| 4010 | `HISTORY_LOAD_FAILED` | 正文 JSONL 非法 / 快照问题 / 分叉导致链不完整 |
| 4011 | `SESSION_CWD_UNAVAILABLE` | `sessions.cwd` 不存在（前端静默忽略 → 点不开） |
| 4013 | `SESSION_WRITER_BUSY` | 同一会话被另一个实例占用写入 |
| 11148 | 工具结果缺少对应调用 | `function_call_result` 的 `callId` 找不到 `function_call` |
| 11149 | 工具调用重复 | 重复 `callId` |
| 10009 | 消息非法 | 记录结构错误 |
| 11136 | 无该模型权限 | 使用了当前账号不可用的模型 ID |

### 2.7 模型目录

- 位置：`storage/user-<uid>-personal/scoped/<hash>/wb-product-config.json` 的 `product-config-snapshot.data.models`；同目录若含 `conversation-list.json`/`home.json` 等则为主作用域（最完整）。
- 实测规模：CN 57 → 65 个模型（自动更新后）、AI 42 个，同 ID 交集约 12 个；`hy4flash-free`、`kimi-k3.2-flash` 两端均可用（不同时间快照可能变化）。
- `contextWindow.defaultLength` 决定会话的上下文窗口；跨账号续聊需同步修正 `context_window`。
- 克隆刚建立时没有自己的 `product-config` 快照，需要借用同品牌原版的目录（见 `docs/ROOT_CAUSE.md` §3）。

### 2.8 会话配套文件

`tasks/<sid>/{1,2,...}.json`（Todo 列表）、`.acp-v2-plan-revision`、`plans/<sid>/`、`artifact-index/<sid>.json`、`changes-index/<urlencoded sid>.json`、`changes-detail/<encoded>/`、`blobs/`、`file-history/`、`user-display/<sid>.json`、`assistant-display/`。

### 2.9 ACP 续聊实验（负结果，已保留脚本）

思路：直接驱动随客户端分发的 `codebuddy-lite-wb.mjs`（`--serve --acp --port 0 --host 127.0.0.1 --auth none`，`ELECTRON_RUN_AS_NODE=1`）做 `session/load`，验证上下文回放。

结果：

- 正确入口是 `--serve --acp`（单独 `--acp` 会进入 `CliExecutor` 立即退出）；
- 独立 CLI 会用 `resolveCustomAuthId` 生成带后缀的 authId，且纯 Node 环境没有 `electron.workbuddyStorage`，无法解密桌面凭证 → `session/load` 返回 `Authentication required`。

结论：放弃独立 ACP 方案，改用**真实 Electron 分身 + 调试端口**验证登录态与界面（`tests/test_e2e_clone.py`）。脚本 `tests/acp_probe.py`、`tests/run_acp_smoke.py` 作为可复现的研究记录保留（其中的会话/路径改为自动探测或环境变量）。

## 3. 其它工程结论

- **中文路径/编码**：Windows 控制台默认 GBK，脚本内统一 `encoding="utf-8"`，子进程输出读取用 `errors="ignore"`。
- **原子写**：同目录临时文件 + `os.replace`；SQLite 写用 `BEGIN IMMEDIATE`。
- **命名互斥锁**：`Local\WorkBuddyMultiSync_SyncMutex` 防止 GUI 守护与命令行同时写。
- **备份轮转**：DB 保留最近 20 次、技能保留最近 15 次。
- **打包**：PyInstaller onefile windowed，依赖隔离在 `.build-deps`（`--paths`），产物约 19 MB；快捷方式通过 ctypes 调 `IShellLinkW`/`IPersistFile` 创建（PowerShell COM 在某些安全策略下会被拦截）。

## 4. v1.3 调研：为什么“跨设备只显示一部分、最新数据没有”

真实四端数据盘点（2026-12-28）发现三个被忽略的本地状态，它们都不在 `sessions` 表里，却直接决定“能不能看到 / 能不能上传最新内容”：

| 位置 | 实测现象 | 后果 | 处理 |
|---|---|---|---|
| `workbuddy.db: workspaces(path PK, last_opened_at)` | `ai-clone` 仅 3 行，缺 `2026-12-27-12-26-00`、`2026-12-26-18-03-50` 等最新工作区登记（`cn-clone` 9 行） | 客户端侧边栏按 `workspaces` 分组显示会话；未登记目录下的会话在分身里“看不到”，看起来只同步了一部分且总是缺最新会话 | `_apply_workspace_rows`：把四端所有存在（`os.path.isdir`）的项目目录与各会话 `cwd` 合并登记，`last_opened_at` 取最大值；不存在的目录不登记 |
| `session_turn_interruptions` / `session_model_switch_events` / `spaces` / `space_folders` | ai-main 有 3 条中断标记、7 条模型切换记录、1 条空间目录，ai-clone 为 0 / 3 / 0 | 同步来的对话缺少“已中断”标记、模型切换分隔与空间目录；AI 端 `space_folders` 只有 3 列（`space_id,path,sort_order`），CN 端 5 列 | `_sync_aux_session_tables`：按目标表实际列自适应写入（`_fit_row_for_table` 取列交集并补 NOT NULL 默认值），`session_model_switch_events.user_id` 映射为目标账号 uid |
| `edge-sync-mapping-v4.db: edge_sync_mapping(session_id, conversation_id, msg_channel, created_at)` | `msg_channel` 形如 `convmsg:<账号uid>`。`ai-main`（当前 uid `4eeb4c5f`）的 10 条会话映射仍指向旧账号 `convmsg:d78765c6`（ai-clone 的账号） | 客户端 EdgeSync 认为这些会话已归属旧账号通道：当前账号下的新消息不会上传到当前账号云端，其他设备只能看到旧账号时期已上传的片段，最新消息缺失 | `_repair_edge_mappings`：对本地存在的会话，若 `msg_channel` 与当前 uid 不一致（或为空以外的旧值），**删除该映射行**（先备份 edge 库），客户端重启后按当前账号重建映射并重新上传完整本地正文 |

### 4.1 借鉴的开源项目

- **`xiaoliuzhuan666/workbuddy-account-migrate`**（GitHub）：跨账号迁移 WorkBuddy 数据的脚本。可复用的经验：
  - 迁移不只要 `sessions` + `projects/*.jsonl`，还要同步 `workspaces` 表、`spaces`/`space_folders` 与附加会话表；
  - `edge-sync-mapping*.db` 的 `msg_channel` 若仍指向旧账号，云端不会重传最新消息——迁移后必须清理旧账号映射让 EdgeSync 重新上传；
  - `account-snapshot.json` 作为登录态权威、迁移前关闭客户端（WAL checkpoint）、迁移后重启客户端刷新内存缓存；
  - 对 `user_id`、`cwd` 与 JSONL 内嵌路径做目标端重映射。
- **`Harvey-Will/workbuddy-tools`**（GitHub）：强调迁移/写入前必须完全退出客户端（运行中会被阻止或缓存覆盖）、凭证使用 DPAPI/keyblob 解密校验。

本项目的实现取舍：不直接搬运其代码，只借鉴“同步范围清单 + 云端映射重置 + 重启生效”的思路；所有写入仍走本项目的 SQLite 事务、整库备份与原子替换，并在重启客户端之前由本工具先同步再启动（`launch_profile(..., do_sync=True)`）。

### 4.2 其它 v1.3 结论

- **“合并校验未通过”根因**：真实健康会话（如 15.6 MB 的 `6061a25d…`）正文中间本身就有被取消/中断的 `function_call`（无配对结果）。旧校验器把它当成非法整段拒绝 → 已改为容忍中断调用，只在合并后未配对数量比来源增多时判失败，并回退采用“最完整/最新”的单一分支（`_pick_single_branch`）。
- **进度/ETA**：以“预计耗时（毫秒）”为工作单位，阶段区间 prepare 0–5%、sessions 5–95%、skills 95–98%、finalize 98–99%；吞吐率按 `state/perf_stats.json` 的 EMA 标定，并对当前会话的 `session_started` 事件平滑推进，保证百分比单调且剩余时间估算稳定。

# 架构与实现说明

## 1. 总览

```text
                 ┌──────────────────────────── 分身管家 GUI / CLI / 托盘守护 ────────────────────────────┐
                 │  main.py  →  gui.App (tkinter)    daemon.SyncDaemon    launcher.launch_with_sync     │
                 └───────────────────────────────────────┬──────────────────────────────────────────────┘
                                                         │
                                             ┌───────────▼───────────┐
                                             │   sync_engine.SyncEngine │   （NamedMutex 串行化）
                                             └───────────┬───────────┘
        ┌──────────────────┬──────────────────┬──────────┴─────────┬────────────────────┬──────────────────┐
        ▼                  ▼                  ▼                    ▼                    ▼                  ▼
  auth_cfg          db_util             jsonl_merge           model_map             health            sync_content
  keyblob/凭证/    快照/事务/行构建     分轮次合并/单链重建    模型目录/映射         体检/修复         blobs/file-history
  用户配置/身份
        │                  │                  │                    │
        └──────────────────┴────────┬─────────┴────────────────────┘
                                    ▼
                    四个实例：cn-main / cn-clone / ai-main / ai-clone
                    （configDir: .workbuddy / .workbuddy-2 / .workbuddy-ai / .workbuddy-ai-2）
```

运行时只依赖 Python 标准库（GUI 用 `tkinter`，数据库用 `sqlite3`）；`pystray` + `Pillow` 仅用于托盘图标与图标生成。

## 2. 实例与隔离（不修改原版）

`profiles.build_profiles()` 生成四个 `InstanceProfile`：

| key | 配置目录 | 深链协议 | 实例号 |
|---|---|---|---|
| `cn-main` | `~/.workbuddy` | `workbuddy://` | （无） |
| `cn-clone` | `~/.workbuddy-2` | `workbuddy2://` | `2` |
| `ai-main` | `~/.workbuddy-ai` | `workbuddyai://` | （无） |
| `ai-clone` | `~/.workbuddy-ai-2` | `workbuddyai2://` | `2` |

启动分身时 `launcher.build_launch_spec()` 注入 WorkBuddy 原生识别的环境变量（由 `app.asar` 源码确认）：

```text
WORKBUDDY_CONFIG_DIR=<clone configDir>
CODEBUDDY_CONFIG_DIR=<clone configDir>
WORKBUDDY_USER_DATA_DIR=<clone configDir>/app
WORKBUDDY_INSTANCE_NUMBER=2
WORKBUDDY_DEEPLINK_SCHEMES=workbuddy2        # 防止分身抢占 workbuddy:// 登录回调
--user-data-dir=<clone configDir>/app
--remote-debugging-port=19321 (cn-clone) / 19322 (ai-clone)   # 仅分身，用于刷新窗口与验证
```

- `app.requestSingleInstanceLock()` 以 `userData` 目录为键 → 原版与分身、两个分身之间互不抢锁。
- 可执行文件定位：`detect_cn_exe()` / `detect_ai_app_exe()` 优先读注册表卸载项，支持 `versions\<ver>\<app>.exe` 版本化目录（取最高版本），兼容 CN 5.11.x 的扁平目录与 5.13.x 的版本化目录。
- 原版文件只读；写入只发生在同步目标的数据目录，且每次写前备份。

## 3. 同步引擎（`sync_engine.SyncEngine`）

`sync_all(reason, force_full, runtime)` 在 Win32 命名互斥锁 `Local\WorkBuddyMultiSync_SyncMutex` 内依次执行：

1. **登录凭证配对同步** `auth_cfg.sync_auth_pair`
2. **四端数据库一致性快照**（`snapshot_db`，SQLite backup API）
3. **会话同步** `_sync_sessions_inner`
4. **内容寻址文件补齐** `sync_content_addressed`（`blobs/`、`file-history/`）
5. **Skills 同步** `_sync_skills_inner`
6. 可选：跨品牌身份文件同步（默认关闭）

### 3.1 会话同步算法

1. **目录构建**：所有非删除（`deleted_at IS NULL`）且有 `cwd` 的行按 `id` 聚合为全局目录；按 `cross_brand` 决定作用域（四端一组，或同品牌一对一组）。
2. **有效 `cwd` 预计算**：`_resolve_effective_cwd` 对目录不存在的会话：优先使用 `space.create_folder_path` / `primary_folder_path`，否则落到 `~/WorkBuddy/_recovered_workspaces/session-<sid8>`；该 `cwd` 对四个目标一致。
3. **参考行选择**：作用域内 `max(updated_at, last_activity_at)`，`custom_title` 优先。
4. **正文定位**：`_locate_session_transcripts` 覆盖 canonical key、legacy 原始路径 key、`.acp-session.json` 别名、全项目目录扫描；同一会话的多个副本都会收集。
5. **合并与校验**：`merge_transcripts(text_sources, sid, dst_plans_dir=占位符)` 合并所有来源 → 每个目标把占位符替换成自己的 `plans/<sid>` 绝对路径 → `validate_transcript_text` 不通过则跳过写入并记警告。
6. **配套文件**：`_collect_session_companions` 收集 `plans/<sid>`、`artifact-index/<sid>.json`、`changes-index/<encoded sid>.json`、`changes-detail/<encoded>/`、`tasks/<sid>/`、`user-display/<sid>.json`、`assistant-display/`；`_collect_child_dir_files` 收集 `projects/<key>/<sid>/` 子目录（子代理、工具结果）。仅补缺或源更新时写入。
7. **忙碌检测**：`_is_target_session_busy` → 延后（`deferred_active`）。
8. **变更检测**：比较目标正文/子文件/`.acp-session.json`/DB 行，全部一致则跳过（幂等，重复同步 `sessions_written = 0`）。
9. **写前备份**：本轮首次修改某目标前 `snapshot_db` 到 `backups/db/<pass>/<key>_workbuddy.db`；被替换的正文备份到 `backups/jsonl/<pass>/<key>/`。
10. **写入**：正文/配套文件/子文件用临时文件 + `os.replace` 原子替换；数据库在单个 `BEGIN IMMEDIATE` 事务里 upsert `sessions`、按需插入 `spaces` 与 `session_usage`，随后 `quick_check`。

### 3.2 会话行构建（`db_util.build_session_row_for_target`）

- 只复制官方 `installSession` 白名单列（`SESSION_COPY_COLS`，与目标库 `PRAGMA table_info(sessions)` 取交集）；
- 强制 `user_id = 目标实例当前 uid`（`profiles.get_uid`：优先 `storage/skeleton/account-snapshot.json`，否则 `sessions` 表多数派）、`transport='local'`、`deleted_at=NULL`、`project_id/buddy_snapshot_id/buddy_binding_json/agent_dirty* = NULL`、`unread=0`；
- 活跃状态（`working/running/streaming/pending`）改写为 `completed`，避免目标端误以为仍在生成；
- 目标库若存在该行且本地已软删除（删除时间不早于来源活动时间），尊重本地删除不覆盖。

### 3.3 模型映射（`model_map.py`）

- 模型目录来自 `storage/user-<uid>-personal/scoped/<hash>/wb-product-config.json` 的 `product-config-snapshot.data.models`（同目录含 `conversation-list.json`/`home.json` 等视为主作用域；按 mtime 缓存）。
- `resolve_model_for_target(src_model, catalog)`：
  1. 目标存在同 ID → 原样保留（无损），对齐 `context_window.defaultLength`；
  2. 别名 / `relatedModels` 命中；
  3. 同族（kimi / glm / gpt / deepseek / hunyuan / minimax / qwen / claude / gemini / grok / doubao），排除 image/video/completion 等非对话模型，按版本与 flash/pro/free 等词打分；
  4. 回退目标默认模型（`isDefault`，或 `auto`/`default`/…）；都没有则置空交给客户端。
- 仅跨品牌时改写；同品牌保持不变。
- **镜像保护**：目标已有合法模型且参考行来自另一品牌但不比目标新 → 保留目标模型与窗口（避免镜像副本把原账号模型改掉）。

### 3.4 登录态、账号独立与账号库（`auth_cfg.py` / `accounts.py`）

**两代客户端凭证存储位置不同（实测）：**

| 版本 | 实际读取/写入的凭证路径 | 实例间是否天然独立 |
|---|---|---|
| CN 5.13.x | `<configDir>/auth/<authId>.info`（`resolveDaemonAuthFilePath` 基于 `WORKBUDDY_CONFIG_DIR`） | 是（每个 configDir 一份） |
| CN ≤5.12 / 迁移前 | `%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\<authId>.info`（一次性迁移到 v2，`.migrated` 标记） | 否（全局共享） |
| AI 5.12.x | `<homedir>/AppData/Local/CodeBuddyExtension/Data/Public/auth/<authId>.info`（`FilePathServiceImpl.basePath = os.homedir()/AppData/Local/CodeBuddyExtension`） | 否（全局共享） |

- `.info` 是明文 JSON：`account`（当前账号 uid/uin/email、加密昵称）、`auth`（加密的 access/refresh token、过期时间、sessionState）、`accounts`/`allAccounts`（历史账号资料）。加密字段用 `keyblob` 包裹的设备密钥解密，`keyblob` 与账号无关，切换账号无需更换。
- **账号独立**（`auth_mode = "independent"`，默认）：`sync_auth_pair` 不再在实例间镜像凭证（旧行为保留为 `auth_mode="follow"`）。
  - CN：5.13.x 本身就是每实例一份 `.info`。
  - AI：给国际分身注入独立 `USERPROFILE`/`HOME`（`<cloneConfigDir>\home`，由 `profiles.ensure_clone_home` 创建），并把 `WorkBuddy`、`WorkBuddy AI`、`Downloads`、`Desktop`、`Documents` 等真实用户目录以 NTFS junction 链回，使分身读到 `<cloneHome>\AppData\Local\CodeBuddyExtension\Data\Public\auth\<authId>.info`，而原版继续读真实用户目录下的全局凭证 → 两者可同时登录不同账号；工作目录与文件位置不变。
  - `profiles.auth_file_path(p)` 统一返回"该实例客户端实际读写的凭证路径"；`get_uid` 优先解析该文件里的 `account.uid`（存在 `.logged-out` 视为未登录），其次账号快照、数据库多数派。
- **初始化/修复环境**：仅当分身从未有过登录态（`clone_auth_settled` 为假：无凭证、无 `.logged-out`、无迁移/播种标记）时，才从同品牌原版复制 keyblob、设备标识、凭证与账号快照作为起点；已登录过或已登出的分身保持自己的账号、keyblob 与快照。
- **账号库**（`accounts.py`，`%LOCALAPPDATA%\WorkBuddyMultiSync\accounts\<brand>\<uid>\`）：`auth.info`（凭证副本）、`account-snapshot.json`、`meta.json`（uid、昵称、uin/email 提示、时间戳、SHA-256、最近应用记录）。`capture_all` 在每次同步与守护轮询（5 秒）时自动收录新账号/刷新 token；`apply_account` 要求实例已关闭（GUI 会先温和关闭并重启），写前备份当前凭证，写入凭证与账号快照，清除 `.logged-out` / 旧 observation 文件，CN 额外补 `.migrated` 标记防止回迁旧全局凭证。
- `keyblob`：克隆首次播种时与同品牌原版 SHA-256 对齐；已有独立账号后保留自己的 keyblob（不同则仅提示，不覆盖）。
- 设备标识：`device-id`、`device-id.machine`、`login-device-nonce`（仅首次播种）。
- 用户配置：`settings.json` 深度合并（`enabledPlugins` 取并集且以源状态为准）、`models.json`/`mcp.json`/`mcp-approvals.json`/`user-state.json`、`app/app-config.json`、`app/session/Local State`、Cookies（SQLite backup）、`local_storage/*.info` 补缺、`storage/skeleton/account-snapshot.json`（仅首次播种；之后由账号库切换负责）。
- 身份与记忆：`user-<uid>-personal/{SOUL,IDENTITY,USER,BOOTSTRAP}.md`、`memory/<uid>_memory.md`。

### 3.5 Skills 同步

- 发现各端 `skills/<name>`；`_validate_skill_dir` 要求 `SKILL.md` 存在非空且 frontmatter 闭合。
- 同名技能以最新 mtime 胜出并补缺文件；覆盖前 `copytree` 备份到 `backups/skills/<pass>/<target>/skills/<name>`；写后逐文件 SHA-256 校验，失败自动从备份回滚。
- 同步后更新目标库 `local_skills`（非 builtin）并递增 `skill_sync_meta.local_index_revision`。

### 3.6 体检与修复（`health.py`）

- `audit_profile`（只读，基于快照）：检查 `cwd_missing`、`transcript_missing`、`transcript_invalid`、`stale_copies`、`uid_mismatch`、`space_orphan`。
- `repair_profile`：先备份 → 修复 `cwd` / `user_id` / `space_id` → 从其他实例或副本重建正文镜像与 `.acp-session.json` → 对损坏文件 `_salvage_valid_lines` 打捞合法行 → 事务更新 DB → `quick_check`。

### 3.7 删除同步（墓碑传播）与手动同步模式

- **墓碑传播**：`_sync_sessions_inner` 先收集所有实例中 `deleted_at IS NOT NULL` 的行，按 `sid` 取最大 `deleted_at`；若该删除时间 ≥ 所有活跃副本的 `max(updated_at, last_activity_at)`，则把该 `sid` 从活跃目录移除，并对作用域内仍为活跃的实例执行 `UPDATE sessions SET deleted_at=? WHERE id=? AND deleted_at IS NULL`（写前整库备份；目标正在运行且该会话处于活跃状态时延后）。若删除后另一端又继续聊过（活跃副本更新），则不删除，已有删除行会在正常同步中被恢复可见。
- **手动同步**：`config["sync_mode"]` 默认 `"manual"`。`SyncDaemon._auto_enabled()` 仅在 `sync_mode=="auto"` 且 `auto_daemon` 为真时为真；手动模式下守护只轮询进程/刷新状态/收录账号，不触发定时或事件同步；GUI 的「立即同步信息」、`--sync-now`、启动前同步、初始化/修复环境仍为显式同步入口。手动模式下关闭实例、退出管家都不再自动同步。

### 3.8 守护、启动器与界面

- `daemon.SyncDaemon`：5 秒轮询进程列表；检测到某实例启动/退出事件立即同步；平时按 `sync_interval_sec`（默认 20 秒）做增量；`sync_now` 线程安全。
- `launcher.launch_with_sync`：同步 → 初始化克隆（首次）→ 以注入环境变量启动分身 → 可选等待窗口就绪；`close_profile` 先 `CloseMainWindow`，再 `taskkill /T`，兜底 `/T /F`；退出后回写同步。
- `cdp.py`：最小 WebSocket 客户端，通过分身调试端口刷新页面或读取页面文本（验证用）。
- `gui.App`：深色 tkinter 界面，四个实例卡片 + 选项栏 + 四个页签（实时同步日志 / 对话体检与修复 / 跨账号接手续聊 / 原理与说明）+ 系统托盘，关闭窗口最小化到托盘。

## 4. 安全不变量

1. 原版程序文件、安装目录只读，不做任何修改。
2. 任何目标写入前都有备份；数据库写入只在事务内；文件写入是原子的。
3. 校验不过的正文绝不写入；合并异常只跳过该会话并告警。
4. 已软删除的会话不会作为内容源传播；目标本地较新的删除会被尊重。
5. 退出登录标记（`.logged-out`）只报告不删除；凭证同步遇到标记即跳过。
6. 所有写入路径在 `backups/` 下可回滚：`db/`（保留最近 20 次）、`jsonl/`、`skills/`（保留最近 15 次）、`repairs/`、`files/`。

## 5. 配置项（`%LOCALAPPDATA%\WorkBuddyMultiSync\config.json`）

| 键 | 默认 | 含义 |
|---|---|---|
| `cross_brand` | `true` | 四端互通；`false` 时仅同品牌原版↔分身 |
| `sync_skills` | `true` | 同步 Skills |
| `sync_user_config` | `true` | 同品牌同步用户配置与身份文件 |
| `cross_brand_identity` | `false` | 是否跨品牌同步 SOUL/USER.md 等 |
| `auto_daemon` | `true` | 守护轮询进程/刷新状态/收录账号 |
| `sync_mode` | `"manual"` | `"manual"`：仅点「立即同步信息」/ CLI / 启动前同步；`"auto"`：定时 + 进程事件触发 |
| `auth_mode` | `"independent"` | 各实例账号独立；`"follow"` 为旧版同品牌凭证镜像（仅 CN 有效） |
| `sync_interval_sec` | `20` | 自动模式下定时增量同步间隔（秒） |
| `repair_missing_cwd` | `true` | 自动映射缺失的 `cwd` |
| `auto_start_windows` | `false` | 开机自启托盘守护 |

# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，版本号遵循语义化版本。

## [1.2.0] - 2026-12-27

### 性能、同步完整性与界面优化

- **增量同步（解决“每次打开都很慢”）**：新增会话级指纹缓存 `state/sync_manifest.json`，未变化的会话跳过重复合并/校验/写入；去掉一次冗余的 `merge_transcripts` 调用。实测二次同步从约 10–15 秒降至约 2.6 秒，12/13 会话走缓存直穿。
- **增量备份（解决“每次从头到尾备份”）**：新增内容寻址备份 `backup_store.py`（`backups/cas/<sha>` + `state/backup_index.json`），按 SHA-256 指纹去重、每个逻辑文件保留最近 20 个版本；未变化的数据库/正文/Skills 不再重复写盘。
- **归档与删除策略**：删除传播前先完成一致性增量备份，并在 `state/deletions.jsonl` 追加只增审计记录（时间、会话、发起端、删除时间）；历史备份永不因删除而丢失，可随时恢复。
- **修复他人电脑/用户文件夹聊天同步不全**：目录收集不再丢弃空/失效 `cwd` 的会话（经 `_resolve_effective_cwd` 修复）；`target_uid` 增加回退链，目标端暂未解析账号时也能写入会话行；新增浅层外部正文目录索引，可发现落在 `projects/` 之外的用户文件夹聊天。
- **手动同步入口更明显**：在选项栏「自动同步」复选框旁直接放置「▶ 立即同步（手动）」按钮，顶部保留大号「⟳ 立即同步」。
- **界面重做**：重新设计配色与层次、卡片两行按钮分组、选项栏两行布局、状态栏显示增量命中与备份省略统计。

## [1.1.0] - 2026-12-26

### 新增：各实例账号独立 + 账号库（一键切换登录账号）

- **修复“分身退出登录并登录新账号后，原版也被切到新账号”**：
  - 凭证不再在实例之间互相同步（`auth_mode` 默认 `independent`，旧的镜像行为保留为 `follow` 可选项）。
  - 国内版 5.13.x：凭证按实例存放于 `<configDir>\auth\<authId>.info`，天然互不影响。
  - 国际版 5.12.x：客户端把凭证放在共享的用户级目录（`%USERPROFILE%\AppData\Local\CodeBuddyExtension\Data\Public\auth\`），因此给**国际分身注入独立的 `USERPROFILE`/`HOME`**（`<分身目录>\home`），并把 `WorkBuddy`、`WorkBuddy AI`、`Downloads`、`Desktop`、`Documents` 等用户目录以 junction 链接回真实目录——分身拥有独立凭证文件，工作目录与行为保持不变。
- **账号库（`%LOCALAPPDATA%\WorkBuddyMultiSync\accounts\<品牌>\<uid>\`）**：自动收录任意实例登录过的账号（凭证 `.info`、账号快照、昵称/UID/UIN/邮箱提示、时间戳与哈希）；`--accounts` 可查看。
- **图形界面「切换账号…」**：每张实例卡片新增按钮，列出该品牌账号库中的账号及正在使用的实例；选择后可「仅切换」或「切换并启动该实例」（运行中会先温和关闭，切换前自动备份当前凭证，自动清除 `.logged-out` 标记并写入账号快照）。
- **命令行**：`python app_src\main.py --accounts`、`python app_src\main.py --switch-account <cn-main|cn-clone|ai-main|ai-clone> <UID>`；`tools/import_account.py` 可从任意 `.info` 文件导入账号到账号库（恢复/迁移用）。
- **「初始化/修复环境」不再覆盖已有独立账号的分身**：仅在分身从未有过登录态时复制同品牌原版账号作为起点；已登录过（或已退出登录）的分身保持自己的账号、keyblob 与账号快照。
- `get_uid()` 优先读取实例实际使用的凭证文件中的 `account.uid`（`.logged-out` 视为未登录），其次账号快照、数据库多数派。
- 守护进程每 5 秒轮询时自动收录新登录的账号并刷新卡片上的账号/登录态显示。
- 测试：新增 `test_account_vault` 与 `test_ai_home_isolation`（合成测试），并在真实环境验证：国际分身切到旧账号时原版仍保持新账号（原版全局凭证文件哈希不变）；切回新账号后界面显示新账号。

### 新增：手动同步按钮与删除同步

- **默认手动同步**（`sync_mode: "manual"`）：守护仍常驻托盘并每 5 秒刷新四端状态/收录账号，但**不再自动触发同步**；点顶部 **「立即同步信息」**（原「立即全量同步」）即对四端做一次全量同步，同账号 / 不同账号、是否同时运行都可用。勾选选项栏「自动同步（不勾选 = 手动点按钮同步）」可恢复定时 + 启动/退出事件触发。
- 手动模式下：关闭实例后不再自动回写同步、退出管家时不再自动最终同步（仅保留显式操作：同步按钮、启动前同步、初始化/修复环境、`--sync-now`）。
- **删除同步（墓碑传播）**：任意一端在客户端里软删除会话（`deleted_at`）后，同步时若该删除时间不早于所有活跃副本的最后活动时间，则把同一 `deleted_at` 写入其余实例的 `sessions` 行（先备份整库）；若删除后另一端又继续聊过（`updated_at` 更新），则以较新的续聊为准，不删除并把其他实例的已删行恢复可见。
- 同步日志/报告新增 `deleted`（删除同步项次），手动同步完成日志显示「写入 / 删除同步 / 延后活跃 / Skills 更新」。
- 守护轮询状态补充 `uid`、`nickname`、`db_exists`、`exe_exists`，卡片账号显示实时更新。
- 测试：新增 `test_deletion_propagation_and_manual_mode`；`test_core.py` 对正在写入的活跃会话/空壳会话按保护策略跳过，保证在真实使用中运行也稳定。

## [1.0.0] - 2026-12-26

首个公开版本。

### 新增

- **双分身**：国内分身（`.workbuddy-2`，深链 `workbuddy2://`）与国际分身（`.workbuddy-ai-2`，深链 `workbuddyai2://`），通过原生环境变量隔离，与原版并行运行，不修改原版任何文件。
- **四端会话互通**：国内原版 / 国内分身 / 国际原版 / 国际分身共享会话（可关闭为仅同品牌同步）；同步会话行、正文、Todo（`tasks/`）、`plans/`、子代理与工具结果目录、artifact/changes 索引、blobs、file-history。
- **防损坏合并**：按 `conversationRequestId` 分轮次合并、按 id 去重择优、全局单链 `parentId` 重建、严格校验（重复 id / 工具调用配对 / 前向链接 / 单链可达），校验不过拒绝写入。
- **安全写入**：SQLite 在线 backup API 快照、`BEGIN IMMEDIATE` 事务、原子替换、写前备份（DB 保留 20 次 / Skills 保留 15 次）、命名互斥锁、活跃会话延后（规避 4013）。
- **登录态保留**：`keyblob` SHA-256 对齐、设备标识复制、登录凭证在旧版全局路径与 5.13.x 每配置路径之间按最新 mtime 双向同步、尊重 `.logged-out` 标记。
- **跨账号无损接手续聊**：模型映射（同 ID 保留 → 别名/关联 → 同族 → 目标默认）并修正 `context_window`；原账号模型不被镜像副本回写覆盖。
- **Skills 同步**：最新版本胜出 + 补缺、覆盖前备份、写后 SHA-256 校验失败自动回滚、残缺技能拦截、更新 `local_skills` 索引。
- **体检与修复**：`cwd_missing` / `transcript_missing` / `transcript_invalid` / `stale_copies` / `uid_mismatch` / `space_orphan`；备份优先修复与损坏行打捞。
- **界面与守护**：深色 tkinter 界面（四端卡片、实时日志、体检修复、接手续聊、原理说明）、系统托盘、`--launch / --sync-now / --verify / --prepare-clones / --tray-only / --refresh-clone`。
- **图标与打包**：三套专属图标（管家 / 国内分身 / 国际分身）、PyInstaller 单文件构建、安装脚本与 6 个快捷方式。
- **测试**：自包含合成测试、真实数据副本测试、真实分身端到端测试、ACP 探针实验。
- **文档**：README、架构说明、根因分析、复现指南、调研笔记、CI 工作流。

### 修复（开源整理期间发现）

- 克隆实例缺少模型目录快照导致跨品牌模型映射被静默跳过的问题（改为借用同品牌原版目录）。
- 跨品牌镜像副本在时间戳相同时回写覆盖原账号会话模型的问题（新增镜像保护）。

[1.1.0]: https://github.com/crt278979/workbuddy-multisync/releases/tag/v1.1.0
[1.0.0]: https://github.com/crt278979/workbuddy-multisync/releases/tag/v1.0.0

# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，版本号遵循语义化版本。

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

[1.0.0]: https://github.com/crt278979/workbuddy-multisync/releases/tag/v1.0.0

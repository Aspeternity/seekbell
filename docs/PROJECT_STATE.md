# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `fix/rc2-engine-data-and-state`（Draft PR #46，目标 `main`）。仓库保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3 与 `v0.10.0-rc.1`（schema `0024`）均已完成。**RC.2（P0-01 至 P0-05，迁移 `0025_runtime_state_cycles`）**已在 PR #46 完成第一轮独立审查反馈修复（H01–H04、M01–M03），等待独立复审：

- **H01 / M03**：`HotlistService` 以持久化 `HotlistRuntimeState.state_generation` 为唯一权威，幂等处理重复/乱序重置回调；通过 `_cache_epoch` 阻止并发 `_load()` 在完整删除后复活旧缓存。
- **H02 / M01**：完整删除网站（选项 B）统一保护 `Outbox` 有效租约、`ManualDelivery` 与 `AlertDelivery` 的真实在途发送（进程活跃集合 + 30 秒窗口，不因历史崩溃孤立记录永久阻塞），SHA-256 确认令牌绑定完整预览计数，数据漂移返回 409 要求重刷确认。
- **H03**：热榜重置/切引擎后保留旧缓存展示，同时 `pending_verify` 脱离旧缓存 TTL，在请求预算允许时立即安排新周期首次验证。
- **H04**：`WebsiteRequestBudget.reserve/failed/succeeded` 在同一 `BEGIN IMMEDIATE` 写事务内原子校验运行代次；RSS 引擎本地退避与热榜读取/重置完全隔离，站级冷却与 `Retry-After` 全路径一致遵守。
- **M02**：重加 RC.1（`0024`）时期已移除且留有旧失败/探测/活动故障的网站时自动开启新运行周期并归档旧活动故障。

## 验证证据

- 新增 `tests/test_rc2_review_fixes.py` 7 项专项竞态与边界测试（修复前 7/7 失败，修复后 7/7 通过），全量后端 `pytest`、真实 Chromium CDP（5 项）、前端 20 套 Playwright 端到端测试、CI 基线检查与 PR #46 全套 GitHub Actions（含 AMD64/ARM64 原生容器验证与 CodeQL）全部执行验证。
- 真实 `FlareSolverr 3.5.2`（Chrome/152）容器受控联调已完成（8 项用例通过）。

## 已知限制

- **官方持证 CloakBrowser（`cloakserve`）尚未完成真实联调实机验收**（`cloakhq/cloakbrowser:latest` 需用户自有 `CLOAKBROWSER_LICENSE_KEY`，本地无授权开发机仅完成官方镜像源码核对与本地真实 Chromium CDP 集成测试；适用于现有 Docker 环境的验证步骤见 `docs/COLLECTION_ENGINES.md` 第 6 节）。
- FlareSolverr 3.5.2 基于 Selenium WebDriver，对纯文本 429 或延迟 JS 跳转可能报 `solution.status=200`/空响应头（已由挑战正文识别与格式校验兜底）。
- 维持单一统一镜像，不开发 P1/P2/LET/补货/组件热更新；版本暂保持 `0.10.0-rc.1`（schema `0025`），待独立复审通过并获授权后再合并与发布 `v0.10.0-rc.2` Pre-release（不更新 `latest`）。

## 下一步

1. 独立复审 Draft PR #46 最新提交；通过且获用户授权后升级 `v0.10.0-rc.2` 预发布并由用户在持证 Docker 环境实机验收。

## 授权

已获用户授权：在 `fix/rc2-engine-data-and-state` 修复 H01–H04、M01–M03 并更新 Draft PR #46 供独立复审。**未授权**合并 `main`、发布正式/预发布版本或更新 `latest`。

## 按需读取

- 本轮修复：`tests/test_rc2_review_fixes.py`、`services/{hotlists,website_removal,request_budget,runtime_state,alerts,target_testing,source_probe,hotlist_probe,operations}.py`、`api/management.py`、`docs/COLLECTION_ENGINES.md`。

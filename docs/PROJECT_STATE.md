# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `fix/rc2-engine-data-and-state`（Draft PR #46，目标 `main`）。仓库保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3 与 `v0.10.0-rc.1`（schema `0024`）均已完成。**RC.2（P0-01 至 P0-05，迁移 `0025_runtime_state_cycles`）**已在 PR #46 完成两轮独立审查反馈修复（H01–H06、M01–M03），等待最终针对性复审：

- **H01 / M03 / H05**：`HotlistService` 以持久化 `HotlistRuntimeState.state_generation` 为唯一权威，并按 key 跟踪缓存/加载/启动代次（`cache_generations`/`loaded_generations`/`started_generations`）；通过 `_cache_epoch` 防止并发 `_load()` 复活旧缓存；即使 Option B 完整删除与并发重加发生乱序回调（新世代先到、旧删除 `clear_cache=True` 后到），也精确清理旧代次缓存而不降级世代或破坏新世代有效缓存与在途任务。
- **H02 / M01**：完整删除网站（选项 B）统一保护 `Outbox` 有效租约、`ManualDelivery` 与 `AlertDelivery` 的真实在途发送（进程活跃集合 + 30 秒窗口），SHA-256 确认令牌绑定完整预览计数，数据漂移返回 409。
- **H03**：热榜重置/切引擎后保留旧缓存展示，`pending_verify` 脱离旧缓存 TTL，在请求预算允许时立即安排新周期首次验证。
- **H04 / H06**：`WebsiteRequestBudget.reserve/failed/succeeded` 在同一 `BEGIN IMMEDIATE` 写事务内原子校验运行代次；统一手动 RSS/热榜连接测试与后台 RSS/热榜的结构化请求预算——四条路径一致遵守有效 HTTP 429 限流与 `Retry-After`，热榜辅助请求带 `Retry-After` 的 503/403 仅写 `retry_after_until` 不污染 RSS `engine_backoff`；区分本地引擎退避与站点访问限制，保持手动 60 秒验证与既有安全边界不变，并统一运行中心、热榜与连接测试界面的等待原因说明。
- **M02**：重加 RC.1（`0024`）已移除且留有旧失败/探测/活动故障的网站时自动开启新运行周期并归档旧活动故障。

## 验证证据

- `tests/test_rc2_review_fixes.py` 9 项专项竞态与边界测试（含 H05、H06 修复前 2/2 失败、修复后 9/9 通过），全量后端 `pytest` 1106 passed、真实 Chromium CDP 5 passed、`ruff`/隐私/版本/离线演示、前端 Prettier/`vue-tsc`/Vite 构建及 Playwright 核心套件（`linuxdo`/`collectors`/`hotlist`/`operations`）与 PR #46 全套 GitHub Actions（含 AMD64/ARM64 原生容器与 CodeQL）验证。
- 真实 `FlareSolverr 3.5.2`（Chrome/152）容器受控联调已完成（8 项用例通过）。

## 已知限制

- **官方持证 CloakBrowser（`cloakserve`）尚未完成持证环境实机验收**（`cloakhq/cloakbrowser:latest` 需用户自有 `CLOAKBROWSER_LICENSE_KEY`，本地无授权开发机仅完成官方镜像源码核对与本地真实 Chromium CDP 集成测试；后续由用户升级 RC.2 后在现有 Docker 环境中完成真实服务测试，步骤见 `docs/COLLECTION_ENGINES.md` 第 6 节）。
- FlareSolverr 3.5.2 基于 Selenium WebDriver，对纯文本 429 或延迟 JS 跳转可能报 `solution.status=200`/空响应头（已由挑战正文识别与格式校验兜底）。
- 维持单一统一镜像，不开发 P1/P2/LET/补货/组件热更新；版本暂保持 `0.10.0-rc.1`（schema `0025`），待最终针对性复审通过并获授权后再进入 `v0.10.0-rc.2` Pre-release 发布流程（不更新 `latest`）。

## 下一步

1. 对 PR #46 最新提交执行最终针对性复审（H05/H06）；通过且获授权后进入 `v0.10.0-rc.2` Pre-release 发布流程（不更新 `latest`），由用户在持证 Docker 环境完成官方 CloakBrowser 实机验收。

## 授权

已获用户授权：在 `fix/rc2-engine-data-and-state` 处理 H05、H06 并更新 PR #46 供最终复审。**未授权**合并 `main`、打 tag/发布 `v0.10.0-rc.2` 或更新 `latest`。

## 按需读取

- 本轮修复：`tests/test_rc2_review_fixes.py`、`backend/seekbell/services/{hotlists,request_budget,source_probe,hotlist_probe,operations}.py`、`frontend/src/{shared.ts,components/{WebsiteConnectionTest,WebsiteHotlistSettings,WebsiteConnectionResult,CommunityHotlist}.vue}`、`docs/COLLECTION_ENGINES.md`。

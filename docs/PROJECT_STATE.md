# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前分支 `fix/rc2-engine-data-and-state`（PR #46，目标 `main`）；保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3 与 `v0.10.0-rc.1`（schema `0024`）已完成。**RC.2（`0.10.0-rc.2`，P0-01 至 P0-05，迁移 `0025_runtime_state_cycles`）**已完成全部修复、项目所有者产品决策修订、NodeSeek 热榜显式 `Retry-After` 持久化收尾与版本号更新，正执行最终 CI 验证、PR #46 合并及 `v0.10.0-rc.2` Pre-release 发布（不更新 `latest`）：

- **外置引擎通用集成与正常生命周期**：CloakBrowser 与 FlareSolverr 按官方接口通用集成，以 HTTP 200 提取有效 RSS/JSON 为成功标准；CloakBrowser 放行正常公网子资源与子框架、不因中间导航提前中止、统一受 `fetch_timeout` 约束，保留 SSRF/私网拦截、主框架同源限制、弹窗关闭、1 MiB 上限与资源清理。
- **统一 2 秒手动冷却与状态清除**：取消 LINUX DO 最小 60 秒间隔（放宽至 10 秒，默认 60 秒）与每周热榜错峰（保留 7 天快照）；全站手动测试统一按站 2 秒冷却；切引擎、手工重置与选项 B 完整删除均清除本地故障与本地调度退避，仅独立保留显式 `Retry-After`（LINUX DO 同源共享 `website_request_states`，NodeSeek RSS 与 `api.bimg.eu.org` 热榜分别持久化在 `website_request_states` 与 `hotlist_runtime_states`）。
- **治理规则**：后续涉及产品功能限制的设计决策必须由项目所有者确认，不得由审查者擅自决定（已写入 `docs/DECISIONS.md`）。

## 验证证据

- 本地验证：全量后端 `pytest` 1110 passed（含 NodeSeek 热榜 `Retry-After` 跨重启/重置/删除持久化与 RSS 隔离回归测试）、真实无头 Chromium CDP 6 passed、`ruff`/隐私/`bump_version --check`/离线演示、前端 Prettier/`vue-tsc`/Vite 构建通过；真实 `FlareSolverr 3.5.2` 容器联调 8/8 通过。PR #46 全量 CI（含双架构容器与 CodeQL）验证通过后合并发布。

## 已知限制

- **官方持证 CloakBrowser（`cloakserve`）尚未完成持证环境实机验收**，将由用户升级 `v0.10.0-rc.2` 后在现有持证 Docker 环境完成实机验收（步骤见 `docs/COLLECTION_ENGINES.md` 第 6 节）。
- `v0.10.0-rc.2` 为 Pre-release，仅发布 `0.10.0-rc.2` 双架构统一镜像，**不更新 `latest`**。

## 下一步

1. 完成 PR #46 合并与 `v0.10.0-rc.2` Pre-release 镜像发布，由用户在现有 Docker 环境实机验收官方持证 CloakBrowser。

## 授权

已获用户明确授权：完成 NodeSeek 热榜 `Retry-After` 小范围修正、更新版本号至 `0.10.0-rc.2`、CI 通过后合并 PR #46 并发布 `v0.10.0-rc.2` Pre-release（不更新 `latest`）。**未授权**更新 `latest` 或发布 `v0.10.0` 正式版。

## 按需读取

- `CHANGELOG.md`、`docs/DECISIONS.md`、`docs/COLLECTION_ENGINES.md`、`backend/seekbell/services/{request_budget,hotlists,hotlist_probe,website_removal}.py`。

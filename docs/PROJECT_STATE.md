# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前分支 `fix/rc2-engine-data-and-state`（Draft PR #46，目标 `main`）；保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3 与 `v0.10.0-rc.1`（schema `0024`）已完成。**RC.2（P0-01 至 P0-05，迁移 `0025_runtime_state_cycles`）**在完成 H01–H05、M01–M03 修复后，已按 2026-12-07 项目所有者明确确认的决策撤销未经授权的产品限制（详见 `docs/DECISIONS.md`）：

- **外置引擎通用集成与正常生命周期**：撤销 P0-01 额外策略约束；CloakBrowser 与 FlareSolverr 按官方接口通用集成，以 HTTP 200 提取到有效 RSS/JSON 为成功标准；CloakBrowser 放行正常公网子资源与子框架、不阻断 Service Worker、不因中间导航响应提前终止、去除 3s/5s/1.5s 短上限并统一由 `fetch_timeout` 约束；保留 SSRF/私网拦截、主框架同源限制、弹窗关闭、1 MiB 上限、总超时与清理。
- **取消网站特定策略**：LINUX DO 最小 RSS 间隔放宽至 10 秒（默认 60 秒）；取消 LINUX DO 每周热榜 60 秒错峰（保留 7 天快照保留与 HTTP/2 保活）；不要求调查网站自动化政策。
- **统一 2 秒手动测试与状态清除**：撤销 H06 发布阻断；全站 RSS/热榜手动测试统一按站 2 秒防连点冷却，仅受 2 秒冷却与显式 `Retry-After` 约束；切引擎、运行中心手工重置与完整删除（选项 B）均清除本地故障与本地调度退避，仅独立保留服务端明确返回的 `Retry-After` 至到期。
- **治理规则**：后续涉及产品功能限制的设计决策必须由项目所有者确认，不得由审查者擅自决定。

## 验证证据

- 本地验证：全量后端 `pytest` 1109 passed、真实无头 Chromium CDP 6 passed、`ruff`/隐私/版本/离线演示、前端 Prettier/`vue-tsc`/Vite 构建、Playwright 核心套件（`linuxdo` 26/26、`collectors` 4/4、`hotlist` 50/50、`operations` 8/8）全部通过；真实 `FlareSolverr 3.5.2` 受控联调 8/8 通过。PR #46 全套 GitHub Actions（含 AMD64/ARM64 容器与 CodeQL）同步运行中。

## 已知限制

- **官方持证 CloakBrowser（`cloakserve`）尚未完成持证环境实机验收**（`cloakhq/cloakbrowser:latest` 需用户自有 `CLOAKBROWSER_LICENSE_KEY`，本地无授权开发机仅完成官方镜像源码核对与本地真实 Chromium CDP 集成测试；升级 RC.2 后由用户在现有 Docker 环境验收，步骤见 `docs/COLLECTION_ENGINES.md` 第 6 节）。
- 维持单一统一镜像；版本暂保持 `0.10.0-rc.1`（schema `0025`），待 PR #46 复核及另行授权后进入 `v0.10.0-rc.2` Pre-release 发布（不更新 `latest`）。

## 下一步

1. 审阅 PR #46 最新改动与全量 CI；获授权后进入 `v0.10.0-rc.2` Pre-release 发布（不更新 `latest`），由用户在持证 Docker 环境完成官方 CloakBrowser 实机验收。

## 授权

已获用户授权：按 2026-12-07 决策在 `fix/rc2-engine-data-and-state` 实施调整并更新 PR #46、跑全量 CI。**未授权**合并 `main`、打 tag/发布 `v0.10.0-rc.2` 或更新 `latest`。

## 按需读取

- `docs/DECISIONS.md`、`backend/seekbell/collectors/{cloakbrowser_engine,flaresolverr_engine}.py`、`backend/seekbell/services/{request_budget,runtime_state,website_removal,source_probe,hotlist_probe}.py`、`tests/test_cloakbrowser_real_cdp.py`。

# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `fix/rc2-engine-data-and-state`（基于 `main` / `v0.10.0-rc.1` 提交 `28b029e`），待提交并创建指向 `main` 的 PR 供独立代码审查。仓库保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3 与 P0 预发布 `v0.10.0-rc.1`（schema `0024`）均已完成。当前已完成 **RC.2（P0-01 至 P0-05）全部开发与本地验证**：

- **P0-01 通用外置采集引擎**：`CloakBrowserEngine` 改用 `no_viewport=True`、主/子框架隔离与 CDP 主框架跟踪、有界动态加载/同源客户端跳转/异步 DOM 等待与明确挑战页中止；`base.py`/`rss.py`/`hotlists.py` 支持 UTF-8 BOM、Chromium 118+ JSON 包装与 CDATA 感知 XML Viewer 提取；`FlareSolverrEngine` 补齐 `maxTimeout + 2s` 读余量与挑战未解超时归类（`access_challenge`）。
- **P0-02 连接测试**：增强 RSS 连接测试并新增独立热榜连接测试（`hotlist_probes`），展示已保存引擎/草稿提醒/外置服务连通状态/分阶段耗时/数据格式与旧周期历史隔离，不写业务数据或热榜缓存。
- **P0-03 运行周期与结构化退避（迁移 `0025_runtime_state_cycles`）**：`source_states` 与 `hotlist_runtime_states` 持久化代次隔离；`website_request_states` 拆分引擎退避/站点冷却/429/`Retry-After`；`system_events` 支持 `phase='closed'` 非恢复归档；在途旧代次/旧引擎任务静默丢弃。
- **P0-04 手工状态重置**：运行中心提供每站独立 RSS 与热榜「重置运行状态」接口与弹窗，清零失败与本地退避、归档旧故障、保留业务数据与有效站点冷却。
- **P0-05 双模式网站移除**：`remove-preview` + `DELETE /websites/{key}` 支持选项 A（默认仅移除网站）与选项 B（实时明细预览、令牌与勾选确认、事务清理 18 张表及内存缓存、校验关联任务与发送中租约）。

## 验证证据

- 后端全量 `uv run --frozen pytest -q -n auto`：**1097 passed**（含 `tests/test_rc2_state_reset_and_removal.py` 10 项迁移/回滚/隔离/清理测试及全部 H01–H08/M01–M06 回归）。
- 真实 Chromium CDP 集成测试 `SEEKBELL_REQUIRE_REAL_BROWSER=1 uv run --frozen pytest -q tests/test_cloakbrowser_real_cdp.py`：**5 passed**。
- 前端全部 20 套 Playwright 端到端测试（桌面+移动，含新增 RC.2 用例）：**100% passed**；`ruff check/format`、`prettier`、`vue-tsc`、`check_privacy.py`、`bump_version.py --check`、`demo`/`runtime_demo`/`backup_demo`、`seekbell.db upgrade/current/check` 全部通过。
- 真实外置服务联调：针对官方 `ghcr.io/flaresolverr/flaresolverr:latest`（v3.5.2 / Chrome 152，`sha256:c80ae007...`）容器与本地受控合成目标完成 8 项端到端验证（BOM+CDATA `</div>` RSS、Chrome 118+ JSON、Meta 跳转、挑战未解归类、超限拦截均通过）；对照官方 `cloakhq/cloakbrowser:latest`（v0.8.0，`sha256:6b80629a...`）镜像内 `cloakserve` 与 `browser.py` 源码核实协议与 `no_viewport=True` 一致性。

## 已知限制

- 官方 `cloakhq/cloakbrowser:latest` 启动 `cloakserve` 需用户自有 `CLOAKBROWSER_LICENSE_KEY`，本地无授权开发机未直接起 `cloakserve` 进程，已通过官方源码核对 + 真实本地 Chromium CDP 覆盖，真机 `cloakserve` 实测仍需用户在持证环境中验收。
- FlareSolverr 3.5.2 基于 Selenium WebDriver，对纯文本 429 或延迟 JS 跳转会提前返回且 `solution.status` 可能报 `200`/空响应头（上游限制，已由挑战正文识别与格式校验兜底）。
- 维持单一统一镜像，不开发 P1/P2/LET/补货/组件热更新；版本暂保持 `0.10.0-rc.1`（schema 已同步 `0025`），待 PR 独立审查通过后再升级 `v0.10.0-rc.2` 预发布（不更新 `latest`）。

## 下一步

1. 在本地完成统一容器镜像构建与 `check_container.py` / `check_release_container.py` 校验。
2. 提交并推送 `fix/rc2-engine-data-and-state`，创建指向 `main` 的 PR 并等待 CI 与独立代码审查；审查通过且获用户确认后再合并并发布 `v0.10.0-rc.2` Pre-release。

## 授权

已获用户授权：在独立分支 `fix/rc2-engine-data-and-state` 完成 RC.2（P0-01–P0-05）开发、测试并提交 PR 供独立审查。**未授权**在审查前合并 `main`、升级发布 `v0.10.0-rc.2` 或更新 `latest` 标签。

## 按需读取

- RC.2 改动：`docs/COLLECTION_ENGINES.md`、`docs/ARCHITECTURE.md`“RC.2 采集引擎完善、运行周期隔离与网站数据管理”、`backend/seekbell/migrations/versions/0025_runtime_state_cycles.py`、`services/{runtime_state,hotlist_probe,website_removal,request_budget,alerts,operations,hotlists,ingestion,collection,source_probe}.py`、`collectors/{base,cloakbrowser_engine,flaresolverr_engine}.py`、`frontend/src/components/WebsiteRemoveDialog.vue`、`tests/test_rc2_state_reset_and_removal.py`。

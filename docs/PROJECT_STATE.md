# 当前状态

更新于 2026-12-06（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `feat/p0-collection-engines`（基于 `after-0.9.3` `9ba1a04` / v0.9.3 `dd4df2d`）。仓库仍保留未跟踪的 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4 及 v0.9.0–v0.9.3 均已发布。**P0 多采集引擎（P0-A 至 P0-F）**已在本地 `feat/p0-collection-engines` 完成实现与离线自动验证：

- 统一采集引擎抽象层（`backend/seekbell/collectors/{base,httpx_engine,cloakbrowser_engine,flaresolverr_engine,manager}.py`），支持原生 HTTPX（默认内置）、外置 CloakBrowser（Playwright `1.65.3` Async CDP，连接独立 `cloakserve`）与外置 FlareSolverr（官方 HTTP API `/v1`）。
- 数据库迁移 `0024_collection_engines`：新增 `collector_engines`、`website_engine_settings`、`source_run_metrics` 及探测/热榜诊断字段，保持 `sources`/`source_runs` 旧列与历史迁移测试兼容。
- 业务与管理接口：`services/collectors.py`、`api/collectors.py`、动态组件版本检测、单任务统一超时预算、共享引擎并发门禁（保留 LINUX DO 站点请求预算与单次失败计数）、`StallWatch` 动态阈值、禁用被引用引擎受影响清单二次确认（不自动切回 HTTPX、不堆积失败记录/退避、重新启用自动恢复）。
- 前端：系统设置新增第 7 项「采集引擎」（`#/settings/collectors`），网站抽屉支持新帖与热榜双引擎（含热榜“跟随新帖”），运行中心与问题详情展示实际引擎、HTTP 状态、分阶段耗时与条目数。
- 镜像与文档：`Dockerfile` 仅增 `libatomic1`（不含本地 Chromium/Xvfb/GeoIP DB），新增 `docs/COLLECTION_ENGINES.md`，同步更新 `ARCHITECTURE.md`、`DECISIONS.md`、`README.md`。

## 已知限制与未验证项

- 仅完成本地 `linux/amd64` 镜像构建与离线合成验证；`uv.lock` 已含 `playwright 1.65.3` / `greenlet 3.5.6` 的 `x86_64` 与 `aarch64` 预编译 wheel，但 `linux/arm64` 原生镜像构建与运行需在 CI 或 arm64 主机验证。
- 尚未在真实目标网站（NodeSeek / LINUX DO）及真实长期运行的外部 `cloakserve` / `FlareSolverr` 容器上做长稳验收。
- P1/P2（LET、补货/价格监控、自定义网页、自动故障切换、代理池、组件管理中心热更新）严格未提前开发。

## 下一步

1. 用户审阅 `feat/p0-collection-engines` 改动、文档与镜像体积评估，决定是否开启外部实机联调、推送 PR 跑双架构 CI 或安排后续发版。
2. 升级到 schema `0024_collection_engines` 前须完整备份；回退旧版需先恢复对应 `0023` 备份再启旧镜像。
3. 其余待议项维持不变：WebDAV 远程副本（暂缓）、备份第三期升级前备份、程序日志、未跟踪 `assets/brand/` 图标。

## 授权

本次授权范围限于在本地 `feat/p0-collection-engines` 分支实施与验证 P0 多采集引擎；**未授权**合并 `main`、推送远端、发布镜像/Release、部署或真实外发消息。

## 按需读取

- 多采集引擎：`docs/COLLECTION_ENGINES.md`、`ARCHITECTURE.md`“P0 多采集引擎架构”、`DECISIONS.md` 2026-12-06、`backend/seekbell/collectors/`、`services/{collectors,collection,hotlists,source_probe,operations,stalls}.py`、`api/{collectors,management}.py`、`frontend/src/{collectors.ts,pages/CollectorSettings.vue,pages/Websites.vue,components/WebsiteHotlistSettings.vue}`。
- 备份/设置/告警/运行中心：见 `ARCHITECTURE.md` 各对应章节与 `README.md`。

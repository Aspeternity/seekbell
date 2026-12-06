# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `feat/p0-collection-engines`，对应 Draft PR #45（目标 `main`）。仓库仍保留未跟踪的 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4 及 v0.9.0–v0.9.3 均已发布。**P0 多采集引擎**已在 `feat/p0-collection-engines`（PR #45）通过三轮独立代码审查（修复 H01–H08、M01–M06 并新增真实 Playwright + Chromium CDP 集成测试 `tests/test_cloakbrowser_real_cdp.py`），现进入 **`v0.10.0-rc.1` 预发布（Pre-release）**流程：

- 版本号已通过 `scripts/bump_version.py 0.10.0-rc.1` 同步至 `pyproject.toml`（`0.10.0rc1`）、`uv.lock`、`frontend/package.json`、`deploy/compose.portainer.yaml`（schema `0024`）及 `CHANGELOG.md`。
- 发布安全核查确认：`release_preflight.py` 与 `release_images.py` 严格保证预发布只推送 `:0.10.0-rc.1` 双架构（`amd64`/`arm64`）镜像标签，绝不更新 `latest` 或任何稳定版浮动标签；保持单一统一镜像不拆分。

## 已知限制与未验证项

- 外部浏览器 DNS 解析与出站连接发生在外部 `cloakbrowser` / `flaresolverr` 容器内，防 DNS Rebinding 与内网/云元数据出站隔离依赖宿主防火墙/Docker 网络策略。
- 浏览器响应体大小限制为多层尽最大努力提前中止 + `response.body()` 读后权威字节校验，非外部 Chromium 进程内严格零分配读前内存上限。
- 待用户在现有 Docker VM 通过正常升级至 `0.10.0-rc.1` 完成实机验收后，再发布 `v0.10.0` 正式版并更新 `latest`。
- P1/P2（LET、补货/价格监控、自定义网页、自动故障切换、代理池、组件管理中心热更新）严格未开发。

## 下一步

1. 合并 PR #45 至 `main`，创建 GitHub Pre-release `v0.10.0-rc.1` 触发双架构镜像构建发布与匿名核对。
2. 用户在现有 Docker VM 备份数据后升级 `0.10.0-rc.1` 进行实机验收；验收通过后再发布 `v0.10.0` 正式版并更新 `latest`。
3. 其余待议项维持不变：WebDAV 远程副本（暂缓）、备份第三期升级前备份、程序日志、未跟踪 `assets/brand/` 图标。

## 授权

已获用户明确授权：将 PR #45 转为正式 PR 并在检查通过后合并 `main`、升级版本至 `v0.10.0-rc.1`、创建 GitHub Pre-release 并发布 AMD64/ARM64 双架构预发布镜像（不更新 `latest`，不拆分镜像，不开发 P1/P2）。

## 按需读取

- 多采集引擎：`docs/COLLECTION_ENGINES.md`、`ARCHITECTURE.md`“P0 多采集引擎架构”、`DECISIONS.md` 2026-12-06、`backend/seekbell/collectors/`、`services/{collectors,collection,hotlists,source_probe,operations,stalls}.py`、`api/{collectors,management}.py`、`tests/test_p0_review_fixes.py`。
- 备份/设置/告警/运行中心：见 `ARCHITECTURE.md` 各对应章节与 `README.md`。

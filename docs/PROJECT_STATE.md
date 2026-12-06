# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `feat/p0-collection-engines`，对应 Draft PR #45（目标 `main`）。仓库仍保留未跟踪的 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4 及 v0.9.0–v0.9.3 均已发布。**P0 多采集引擎**已在 `feat/p0-collection-engines`（Draft PR #45）完成初版交付并通过 GitHub Actions 双架构（`amd64` + `arm64`）与 CodeQL 验证；现已完成独立代码审查全部 11 项问题（H01–H05、M01–M06）的逐项复核、最小复现测试与修复：

- **高优先级（H01–H05）**：CloakBrowser / FlareSolverr 全阶段异常收敛与真实 `Runtime` 故障隔离；LINUX DO 新帖引擎禁用后 `collection_priority` 不再阻塞独立可用热榜；取消时强制回收 `goto_task`/`oversize_task`/`redirect_task` 并改用同步 waiter 队列消除并发名额竞态；`BrowserContext` 级路由/私网/混淆 IP/弹窗/重定向拦截并补充外置容器网络层隔离文档；热榜分离 `config_blocked_code` 与访问退避状态。
- **中优先级（M01–M06）**：`record_engine_check` 持久化前二次校验配置 `revision`；GeoIP 区分显式标记与新启动，避免静态时区误报 `active`；`browser_busy` 作为资源竞争延后处理不记故障/告警；CDP 发现/驱动启动/握手严格共享单一 `connect_timeout`；运行中心明确区分配置引擎、上次尝试引擎与缓存来源引擎；`HotlistService.wake()` 通过 `call_soon_threadsafe` 解决跨线程安全。
- **镜像体积核查**：Playwright Python 包内嵌 Node 驱动（`playwright/driver/node` 146 MiB、`driver/package` 14 MiB、Python 绑定 7 MiB、`greenlet` 2.5 MiB）与 `libatomic1`（45 KiB）构成全部增量（`.venv` 层 +177 MB，总镜像 ~521 MB，零 Chromium/Xvfb/GeoIP DB）；按要求未拆分镜像版本。

## 已知限制与未验证项

- 外部浏览器 DNS 解析与出站连接发生在外部 `cloakbrowser` / `flaresolverr` 容器内，防 DNS Rebinding 与内网出站隔离仍依赖宿主防火墙/Docker 网络策略。
- 尚未在真实目标网站（NodeSeek / LINUX DO）及真实长期运行的外部 `cloakserve` / `FlareSolverr` 容器上做长稳验收。
- P1/P2（LET、补货/价格监控、自定义网页、自动故障切换、代理池、组件管理中心热更新）严格未开发。

## 下一步

1. 等待 Draft PR #45 独立审查复核及双架构 CI 最终确认，决定是否开展实机联调、拆分镜像方案评估或后续合并发布。
2. 升级到 schema `0024_collection_engines` 前须完整备份；回退旧版需先恢复对应 `0023` 备份再启旧镜像。
3. 其余待议项维持不变：WebDAV 远程副本（暂缓）、备份第三期升级前备份、程序日志、未跟踪 `assets/brand/` 图标。

## 授权

已授权在 `feat/p0-collection-engines` 实施审查修复、重新执行全量回归测试、推送远端触发双架构 CI 并更新 Draft PR #45；**未授权**合并 `main`、发布正式版本/镜像、升级生产环境、拆分镜像版本或开发 P1/P2。

## 按需读取

- 多采集引擎：`docs/COLLECTION_ENGINES.md`、`ARCHITECTURE.md`“P0 多采集引擎架构”、`DECISIONS.md` 2026-12-06、`backend/seekbell/collectors/`、`services/{collectors,collection,hotlists,source_probe,operations,stalls}.py`、`api/{collectors,management}.py`、`tests/test_p0_review_fixes.py`。
- 备份/设置/告警/运行中心：见 `ARCHITECTURE.md` 各对应章节与 `README.md`。

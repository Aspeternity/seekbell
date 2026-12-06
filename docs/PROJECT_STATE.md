# 当前状态

更新于 2026-12-07（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `feat/p0-collection-engines`，对应 Draft PR #45（目标 `main`）。仓库仍保留未跟踪的 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4 及 v0.9.0–v0.9.3 均已发布。**P0 多采集引擎**已在 `feat/p0-collection-engines`（Draft PR #45）完成初版交付及两轮独立代码审查修复（H01–H08、M01–M06），并补充真实 Playwright + Chromium CDP 集成测试：

- **第一轮审查（H01–H05、M01–M06）**：CloakBrowser / FlareSolverr 全阶段异常收敛与真实 `Runtime` 故障隔离；LINUX DO 新帖引擎禁用后 `collection_priority` 不阻塞独立可用热榜；取消回收与同步 waiter 队列门禁；`BrowserContext` 级路由/私网/混淆 IP/弹窗/重定向限制与外置容器隔离文档；热榜分离 `config_blocked_code` 与访问退避；测试落库 `revision` 二次校验、严格 GeoIP 判定、`browser_busy` 资源竞争延后、连接阶段单一截止时间、三类引擎诊断解耦及 `HotlistService.wake()` 跨线程安全。
- **第二轮审查（H06–H08 + 真实 Chromium CDP 实测）**：修复 `context.on("page")` 在 `new_page()` 时误关主采集页（确立主页面所有权后再绑弹窗清理）；修复 `_await_shielded()` / `_cleanup()` 忽略清理期取消返回值并实现各清理步骤分摊预算（单次/多次取消、清理失败与超时均保资源释放、名额归零且正确传播 `CancelledError`）；消除 `goto()` 至 `response.body()` 之间的超限竞态，新增 CDP `Fetch.enable` Response 阶段提前阻断不安全 3xx 重定向与超限 `Content-Length`，并诚实文档化非零分配读前内存上限边界；新增 `tests/test_cloakbrowser_real_cdp.py`（真实 Chromium CDP + 本地合成服务验证 RSS/JSON、动态页弹窗/子资源/重定向、大响应/分块/gzip/取消与外置服务崩溃恢复），并接入 CI `collectors` 浏览器分片强制运行。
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

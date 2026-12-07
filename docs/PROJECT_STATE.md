# 当前状态

更新于 2026-12-08（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前分支 `fix/rc2-cloakbrowser-http-307`（PR #47，目标 `main`）；保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3、`v0.10.0-rc.1` 与 `v0.10.0-rc.2`（schema `0025`）已完成。**RC.3（`0.10.0-rc.3`，保持 schema `0025` 不变）**完成针对 RC.2 实机验收中 CloakBrowser 间歇性返回 `http_307` 的专项根因修复、脱敏诊断日志补充与真实 Chromium 回归测试，PR #47 独立源码审查通过，正执行版本号更新至 `0.10.0-rc.3`、最终 CI 验证、PR #47 合并及 `v0.10.0-rc.3` Pre-release 与 AMD64/ARM64 镜像发布（不更新 `latest`）：

- **CloakBrowser HTTP 307 专项修复**：`_on_page_response` 跳过携带有效 `Location`（或 `Non-Authoritative-Reason`/`redirected_to`）的中间 HTTP 3xx 跳转并跟踪 `pending_redirect`；响应/失败监听改用严格主框架判定防弹窗/子框架干扰；`nav_cursor` 单调前向选择与 `_follow_redirected_to()` 杜绝 `307 -> HTML` 回退选中旧 307；`_read_checked_response` 在非 HTML 非 200 短路前优先校验并跟随 3xx 重定向；监听 `requestfailed` / `Network.loadingFailed` 在途等待并快速收敛重定向循环。
- **脱敏诊断日志**：异常 `WARNING` / 正常 `DEBUG` 记录 `status_trail`、`location`、`content_type`、`final_url`、`nav_failure`、`stage`，剥离凭据/query/fragment/控制字符与 Playwright `Call log`。
- **数据库与发布边界**：schema 保持 `0025` 不变，可与 `0.10.0-rc.2` 直接互切；仅发布 `v0.10.0-rc.3` Pre-release 及双架构镜像，**不更新 `latest`**。

## 验证证据

- 修复前/后对比（`SeekBell-Dev`，真实无头 Chromium CDP）：`d36ba2e` 原始引擎运行新增 `test_real_cdp_http_307_redirects_and_sanitized_diagnostics` **FAILED**（`cloakbrowser_engine.py:1476` 抛出 `SourceFailure: http_307`）；修复后提交 `37aab83d` 本地定向 35 passed（真实 Chromium CDP 7/7 passed），PR #47 全量 CI **14/14** 通过（Run `47866427374` / CodeQL `47866420839`，后端 1113 passed）。
- 版本号 `0.10.0-rc.3` 与 `CHANGELOG.md` 提交后由 PR #47 最终 CI 验证通过并合并发版。

## 已知限制

- 待发布 `v0.10.0-rc.3` 固定 Digest 镜像后，由用户在现有持证 CloakBrowser Docker 环境中完成实机复验。

## 下一步

1. 完成 `0.10.0-rc.3` 最终 CI 验证、合并 PR #47 并发布 `v0.10.0-rc.3` Pre-release 与双架构镜像（不更新 `latest`），向用户提供固定 Digest 镜像地址供实机复验。

## 授权

已获用户明确授权：更新版本号至 `0.10.0-rc.3`、更新 `CHANGELOG.md` 与 `docs/PROJECT_STATE.md`、完成最终 CI 并合并 PR #47、发布 `v0.10.0-rc.3` Pre-release 及 AMD64/ARM64 镜像（保持 schema `0025` 不变、**不更新 `latest`**）。**未授权**更新 `latest` 或发布 `v0.10.0` 正式版。

## 按需读取

- `CHANGELOG.md`、`docs/IMAGE_RELEASE.md`、`backend/seekbell/collectors/cloakbrowser_engine.py`、`tests/test_cloakbrowser_real_cdp.py`。

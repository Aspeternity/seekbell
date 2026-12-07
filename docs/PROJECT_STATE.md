# 当前状态

更新于 2026-12-08（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前分支 `fix/rc2-cloakbrowser-http-307`（基于 `main@d36ba2e`，Draft PR 目标 `main`，待独立源码审查）；保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3、`v0.10.0-rc.1` 与 `v0.10.0-rc.2`（`d36ba2e`，PR #46，未更新 `latest`）已完成。RC.2 持证 CloakBrowser 实机验收 LINUX DO RSS 时发现间歇性 `http_307`（23:39–23:41 正常 200，23:42–23:43 连续 `http_307`，耗时 1.04–1.08s）。

## 进行中

已完成 CloakBrowser HTTP 307 专项根因修复、脱敏诊断日志与真实 Chromium 回归测试，并提交至 `fix/rc2-cloakbrowser-http-307` Draft PR 等待审查与全量 CI：

- `backend/seekbell/collectors/cloakbrowser_engine.py`：
  1. `_on_page_response` 跳过带有效 `Location`（或 `Non-Authoritative-Reason`/`redirected_to`）的中间 HTTP 3xx 跳转响应，仅记录诊断状态链与在途 `pending_redirect`，不再提前入队或唤醒最终响应选择；响应/失败监听改用严格主框架判定（`fail_closed=False`），防止弹窗/子框架干扰。
  2. 用单调前向游标 `nav_cursor` 与 `_follow_redirected_to()` 替换 `reversed(nav_responses)` 回溯，修复 `307 -> HTML` 场景下回退选中旧 307 并误报 `http_307`（含掩盖 `403` 挑战）的缺陷。
  3. `_read_checked_response` 在非 HTML 非 200 短路前优先识别 3xx 重定向（先验同源边界，再跟随 `redirected_to`/等待在途跳转目标），避免对 3xx 调用 `body()` 或提前短路；无 `Location` 终端 307 仍快速按 `http_307` 返回。
  4. 监听 `page.on("requestfailed")` 与 CDP `Network.loadingFailed`，`_await_dynamic_settle` 及 `body()` 被抢占恢复在 `pending_redirect` 在途时持续等待直至目标响应或失败（对 `ERR_TOO_MANY_REDIRECTS` 循环快速收敛为 `http_307`）。
  5. 新增脱敏诊断日志（异常 `WARNING`、正常 `DEBUG`），记录 `status_trail`、`location`、`content_type`、`final_url`、`nav_failure`、`stage`，剥离凭据、query、fragment、控制字符与 Playwright `Call log`。
- `tests/test_external_engines.py`：新增脱敏函数与 307 响应选择/非主框架隔离单元测试。
- `tests/test_cloakbrowser_real_cdp.py`：新增本地受控 HTTP 服务标准 307 至 RSS/JSON、链式/同 URL+Cookie、`307->HTML->JS->307`、客户端导航/POST 遇 307、`307->403` 挑战、无 `Location` 307、307 循环与跨端口禁止 307 的真实 Chromium CDP 回归测试。

验证证据（`SeekBell-Dev`）：
- 修复前对比（临时 worktree `d36ba2e` 加载旧 `cloakbrowser_engine.py` 运行新增真实 Chromium 307 回归测试）：`test_real_cdp_http_307_redirects_and_sanitized_diagnostics` **FAILED**（在 `cloakbrowser_engine.py:1476` 抛出 `SourceFailure: http_307`）。
- 修复后本地验证：`SEEKBELL_REQUIRE_REAL_BROWSER=1 .venv/bin/pytest` 定向 35 passed（含真实 Chromium CDP 7/7 passed）、`ruff check` / `ruff format --check`、`check_privacy.py --identity` 通过；全量验证由 Draft PR CI 执行；持证 CloakBrowser 实机复验待审查后安排。

## 下一步

1. 完成独立源码审查并确认 Draft PR 全量 CI 结果。
2. 待用户另行明确授权后再决定是否合并 `main` 或发布新版本（不修改 `latest`）。

## 授权

本轮已授权：切出独立修复分支 `fix/rc2-cloakbrowser-http-307`，提交推送本轮 HTTP 307 专项修复，创建 Draft PR 并触发全量 CI。**未授权**合并 `main`、发布新版本或修改 `latest`。

## 按需读取

- `backend/seekbell/collectors/cloakbrowser_engine.py`、`tests/test_cloakbrowser_real_cdp.py`、`tests/test_external_engines.py`、`docs/COLLECTION_ENGINES.md`。

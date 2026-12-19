# 当前状态

更新于 2026-12-19（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前分支 `fix/delivery-recovery-loop`（基于 `main` `25651ef`，即 `v0.10.0-rc.3`）；保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

M0–M4、v0.9.0–v0.9.3 与 `v0.10.0-rc.1`～`rc.3`（schema `0025`）已合并至 `main`。当前在 `fix/delivery-recovery-loop` 完成用户反馈的**通知渠道故障恢复完整闭环**修改并更新版本号至 **`0.10.0`**（schema 保持 `0025` 不变），正推进 PR、全量 CI 合并及 `v0.10.0` 正式版 + `latest` 双架构镜像发布：

- **投递建连容错与快慢两段重试**：`backend/seekbell/notifiers/http.py`（`Timeout(9, connect=6)`）、`backend/seekbell/notifiers/smtp.py`（`SMTP_TIMEOUT=6`）、`backend/seekbell/domain/delivery.py`（默认 `max_attempts=8`、`DEFAULT_RETRY_DELAYS=(5, 15, 30, 60, 120, 240, 300)`，总覆盖约 12.8 分钟，永久错误仍一次即停）。
- **真实发送等价恢复**：`backend/seekbell/services/alerts.py`（`recover_delivery_target`）、`backend/seekbell/services/target_testing.py` 与 `AlertWorker._finish` 在当前 `revision` 且启动晚于故障起点的目标测试、手动重发或告警发送成功时立即解除活动故障，不影响 `Outbox` 与 `DeliveredPost` 去重。
- **故障空闲期低频只读探活**：`HTTPNotifier.probe`（Telegram `GET /getMe`、Bark `GET /ping`；Webhook 跳过）、`SMTPNotifier.probe`（握手+认证不发信）、`ConfiguredNotifier.probe` 与 `DeliveryWorker.probe_idle_once`（仅在故障、启用、空队列、临时网络错误码时按 `60s→120s→300s→600s→900s` 探活，健康期零请求；遇 `permanent_error` 停止探活且不改原错误码）。
- **手动重置与运行中心 UI**：新增 `POST /api/manage/operations/targets/{key}/reset` 复用 `close_fault(..., reason_code="manual_reset")`；`operations.py`、`OperationsStatus.vue`、`ProblemDrawer.vue`、`operations.ts`、`store.ts` 区分 `recovered_at` / `reset_at`、分级顶部横幅、移除空队列“等待自动重试”误导文案并补充手动重置入口。

## 验证证据

- 均基于 `SeekBell-Dev` `/home/dev/projects/seekbell`（`fix/delivery-recovery-loop` 未提交工作区，基线 `25651ef`）：
  - `uv run --frozen ruff check backend tests` & `ruff format --check backend tests`：全部通过（190 files）。
  - `uv run --frozen pytest -n auto -q`：**1134 passed**（含新增 `tests/test_delivery_recovery.py` 21 项用例）。
  - `pnpm --dir frontend format:check && pnpm --dir frontend build`：通过（`vue-tsc` + `vite build`）。
  - `pnpm --dir frontend test:operations && pnpm --dir frontend test:sending`：**14 passed**（operations 10/10 含新增桌面/移动恢复态与重置用例，sending 4/4）。
- `python3 scripts/check_privacy.py`：通过（335 commits, 3274 historical blobs）。

## 已知限制

- 改动仅在本地分支 `fix/delivery-recovery-loop` 工作区完成自动验证，尚未提交、未推送、未构建容器镜像，也未在用户 Docker VM + PassWall2 实机环境复验。
- Webhook 渠道因无标准只读探活接口，故障空队列时依赖测试/手动重发/下次真实发送或手动重置恢复。

## 下一步

1. 推送 `fix/delivery-recovery-loop` 创建 PR 并通过全量 CI，自动合并至 `main` 触发 `v0.10.0` 正式版 Release 与 `latest` 双架构镜像发布，完成后向用户回报固定 Digest 与更新指引。

## 授权

已获用户明确授权：提交并合并通知渠道故障恢复闭环改动、发布 **`v0.10.0` 正式版** 并更新 **`latest`** 标签。

## 按需读取

- `backend/seekbell/domain/delivery.py`、`backend/seekbell/notifiers/{http,smtp,registry}.py`、`backend/seekbell/services/{alerts,delivery,target_testing,operations}.py`、`backend/seekbell/api/management.py`、`frontend/src/pages/OperationsStatus.vue`、`frontend/src/components/ProblemDrawer.vue`、`tests/test_delivery_recovery.py`。

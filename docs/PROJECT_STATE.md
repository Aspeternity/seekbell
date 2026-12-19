# 当前状态

更新于 2026-12-20（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。`v0.10.0` 已合并至 `main`（`f2185ef`）并发布正式版与 GHCR `:0.10.0` / `:latest`（digest `sha256:b54f4cbc550f603b07423be852581db9eba3e54af6ec92f5fc1a086d78fd976f`）。当前分支 `feat/attention-inbox-remove-resend`（基于 `main` `f2185ef`，改动均在工作区未提交）；保留未跟踪 `assets/`（待审，勿改动/提交）。

## 计划位置

已完成用户确认的 **“移除手动重发 + 概览待关注投递收件箱”**并升级版本号至 **`0.10.1`**（schema `0025 → 0026`），正推进 PR、全量 CI 合并及 `v0.10.1` 正式版 + `latest` 双架构镜像发布：

- **迁移与手动重发移除**：新增 `backend/seekbell/migrations/versions/0026_attention_and_drop_manual.py`（`outbox.acknowledged_at` + `DROP TABLE manual_deliveries`）；删除 `backend/seekbell/services/manual_sending.py`，移除 `ManualDelivery`、`/resend*`、`/history/manual*` 及前端“手动重发”标签/弹窗，保留目标测试（`services/target_testing.py` 与 `SendDialog.vue` 原批准样式）。同步更新 `deploy/compose.portainer.yaml` schema 注释至 `0026`。
- **7 天待关注收件箱与自动/显式知晓**：`backend/seekbell/services/history.py`（`ATTENTION_WINDOW_SECONDS = 7 * 86400`、`attention_condition`、`acknowledge_delivery`、`acknowledge_all_failed`）、`backend/seekbell/api/history.py`（与 `overview` 共用 `Depends(snapshot_time)`，新增 `status=attention` 与 `/acknowledge`、`/acknowledge-all`）及 `backend/seekbell/services/overview.py` 统一口径：仅计入 `retry` 与近 7 天未确认的 `failed`（保留 `status='failed'`、`uncertain` 与去重账本）。
- **前端体验**：`Overview.vue` 0 条显示绿色“正常”，`>0` 直达 `/operations/deliveries?status=attention`；`Records.vue` 增加“待关注”筛选、顶栏提示条与“全部标为已知晓”、行内“原帖 ↗”（自动知晓）与“已知晓”按钮、详情页“打开原帖 ↗”及打开详情自动知晓并显示“已知晓时间”。

## 验证证据

- 均基于 `SeekBell-Dev` `/home/dev/projects/seekbell`（`feat/attention-inbox-remove-resend` 工作区，基线 `f2185ef`）：
  - `uv run --frozen ruff check backend tests` & `ruff format --check backend tests`：全部通过（191 files）。
  - `uv run --frozen pytest -n auto -q`：**1129 passed**（含新增 `tests/test_delivery_attention.py` 9 项用例，覆盖 7 天窗口、幂等知晓、`0026` 升降级及 404 检查）。
  - 离线演练 `seekbell.services.{demo,runtime_demo,backup_demo}`：全部通过（`database_revision: 0026_attention_and_drop_manual`）。
  - `pnpm --dir frontend format:check && pnpm --dir frontend build`：通过（`vue-tsc` + `vite build`）。
  - Playwright 11 套件共 **66 passed**（桌面+移动）：`test:sending` (4)、`test:history` (4)、`test:history-ui-fixes` (8)、`test:operations` (10)、`test:first-entry` (8)、`test:approved-ui` (8)、`test:workspace-stability` (8)、`test:ui` (8)、`test:backup` (2)、`test:retention` (2)、`test:collectors` (4)，含真实后端详情自动知晓闭环及行内原帖/单条/批量知晓验证。
- 版本一致性与隐私检查：`python3 scripts/bump_version.py --check`（`Version 0.10.1 is consistent.`）与 `python3 scripts/check_privacy.py`（通过）。

## 已知限制

- 改动仅在本地分支 `feat/attention-inbox-remove-resend` 工作区完成自动验证，尚未提交、推送、建 PR、升级版本号或发布容器镜像；也未在用户实机数据库升级 `0025 → 0026` 后验收。
- `outbox.acknowledged_at` 仅控制“待关注”提醒，不会修改历史 `failed` 状态或删除记录。

## 下一步

1. 推送 `feat/attention-inbox-remove-resend` 创建 PR 并通过全量 CI，合并至 `main` 后创建 `v0.10.1` 正式版 Release 触发双架构镜像构建与 `latest` 更新，完成后回报固定 Digest 与更新指引。

## 授权

已获用户明确授权：提交并合并本轮改动、发布 **`v0.10.1` 正式版** 并更新 **`latest`** 双架构镜像标签。

## 按需读取

- `backend/seekbell/migrations/versions/0026_attention_and_drop_manual.py`、`backend/seekbell/services/{history,overview,target_testing}.py`、`backend/seekbell/api/{history,sending}.py`、`frontend/src/pages/{Overview,Records,NotificationRecords}.vue`、`frontend/src/components/SendDialog.vue`、`tests/test_delivery_attention.py`。

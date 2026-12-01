# 当前状态

更新于 2026-12-02（Asia/Shanghai）。

## 开局

正式环境为 SeekBell-Dev 的 `/home/dev/projects/seekbell`，先运行 `python3 scripts/dev_status.py`。当前工作分支为 `after-0.9.3`（基于 `origin/main` `dd4df2d`，即已发布的 v0.9.3）。v0.9.3 发布提交、双架构镜像 digest 与附件校验见 [v0.9.3 发布记录](history/2026-12-01-v0.9.3发布.md)；更早版本见 [v0.9.1 发布记录](history/2026-11-12-v0.9.1发布.md)。

## 计划位置

M0–M4 完成；v0.8.0 运行中心、v0.9.0（设置六类、备份重构与自动备份、数据页内容上限、告警审查、运行中心美化与内容记录、换页不闪）、v0.9.1（内容上限即时执行、清理积压加速、热榜保持展开、启动崩溃竞态修复）、v0.9.2（采集稳定性与“下一轮”告警口径，main `16c3e2e`）、v0.9.3（单站点 TLS 异常隔离与恢复，main `dd4df2d`）均已发布。WebDAV 远程副本暂缓（用户 11-11）；备份第三期为升级前备份，见[方案](plans/2026-11-10-备份重构方案.md)顶部调整说明。运行中心阶段三的链接/ID 搜索与查不到说明经用户决定不做（11-12）。M5 真实 RSS、四渠道和恢复验收未完成。

## 进行中

v0.9.3 已完成合并与自动发版（[Release v0.9.3](https://github.com/Aspeternity/seekbell/releases/tag/v0.9.3)，索引 digest `sha256:f16d5359977aaece3549dd2c8658cc606553acba6507895786c5b8e05e3b909f`），线上实机升级与 TLS 恢复效果仍待用户验证；0.9.0/0.9.1 界面用户亦未逐项复审。

另有未提交的 `assets/brand/` 图标（待审）。

## 下一步

1. 用户实机升级 v0.9.3 后观察线上采集恢复情况，以及问题历史中 `connect_timeout` 与 `timeout` 的比例，判断线路还是论坛响应；0.9.x 之间无迁移（schema `0023`）可直接切换，0.8.x 升级前须先完整备份（回退唯一依据）。部署和真实发送需用户另行授权或亲自执行。
2. WebDAV 远程副本（暂缓）：先出简短方案请用户确认细则（上传是否加密、配置位置与字段、NAS 保留份数、上传哪些类型、失败故障、从 NAS 恢复、测试连接），CI 用模拟 WebDAV 服务。
3. 备份第三期升级前备份；程序日志待议；图标采用。
4. 本地累积期间 CI 不运行：大改动后可在本机跑相关容器检查（`docker build -t seekbell:candidate .` 后 `python3 scripts/check_{container,backup_container,release_container,proxy_container}.py seekbell:candidate --revision $(git rev-parse HEAD)`）；本机全量后端可用 `uv run --frozen pytest -q -n auto`（约 22 秒）提前暴露时序问题。

## 授权

12-01 授权的 0.9.3 发布已完成（GitHub noreply 身份提交与合并）；镜像由用户自行部署。后续改动先本地累积，发版时机与远程操作由用户另行授权。

## 按需读取

- 备份：SPEC 6.5.3–6.5.5、BACKUP_RESTORE、ARCHITECTURE“备份重构第一期/第二期”“备份导入”、`backend/seekbell/{backup.py,services/backups.py,services/backup_schedule.py,api/backups.py}`、`frontend/src/{pages/BackupSettings.vue,components/BackupScheduleSettings.vue,components/BackupRestoreWizard.vue,backups.ts}`。
- 设置：SPEC 6.5.2、UI_DESIGN“系统设置六类”、`frontend/src/settings.ts`、`api/settings.py`。
- 数据页：SPEC 6.5.6、UI_DESIGN“数据页”、ARCHITECTURE“内容上限与自动回收”、`services/{retention,maintenance}.py`、`db/runtime.py`、`pages/RetentionSettings.vue`。
- 告警：SPEC 6.5.7、ARCHITECTURE“告警审查”、UI_DESIGN“告警页（2026-11-11美化重构）”、`services/{alerts,stalls}.py`、`pages/AlertsSettings.vue`。
- 运行中心与内容记录：UI_DESIGN“运行中心美化”、docs/plans/2026-11-09 方案、pages/{Operations,OperationsStatus,Content}.vue、services/{operations,fault_guide,alerts,runtime}.py。
- 发布/实机：IMAGE_RELEASE 正式发布段、ROADMAP 当前阶段、ACCEPTANCE；图标见 `assets/brand/README.md`。

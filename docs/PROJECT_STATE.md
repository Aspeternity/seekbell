# 当前状态

更新于 2026-12-01（Asia/Shanghai）。

## 开局

正式环境为SeekBell-Dev的`/home/dev/projects/seekbell`，先运行`python3 scripts/dev_status.py`。0.9.3 发布分支为 `release/0.9.3`，基于已发布的 0.9.2（main `16c3e2e`）。上一版的 main 提交和镜像见[v0.9.1 发布记录](history/2026-11-12-v0.9.1发布.md)。

## 计划位置

M0–M4完成；v0.8.0运行中心、v0.9.0（设置六类、备份重构与自动备份、数据页内容上限、告警审查、运行中心美化与内容记录、换页不闪）、v0.9.1（内容上限即时执行、清理积压加速、热榜保持展开、启动崩溃竞态修复）已发布。WebDAV远程副本暂缓（用户11-11）；备份第三期为升级前备份，见[方案](plans/2026-11-10-备份重构方案.md)顶部调整说明。运行中心阶段三的链接/ID搜索与查不到说明经用户决定不做（11-12）。M5真实RSS、四渠道和恢复验收未完成。

## 进行中

11-13 的 0.9.2 发布交接记录（当次授权推送、PR、发版）：本地分支`after-0.9.1`合为PR，内容为采集稳定性优化与告警“下一轮”口径（DECISIONS 11-12条、SPEC 6.2末段与告警段、ARCHITECTURE“2026-11-12采集稳定性”、CHANGELOG 0.9.2）。本机证据（SeekBell-Dev工作区，基于9555469）：后端全量1052通过、ruff/prettier通过；`pnpm build`后`test:operations`8项、system告警与告警设置用例通过。未做真实网络验证。0.9.0/0.9.1界面用户未逐项复审。

12-01 在本地修复了单次 TLS 异常导致所有采集停止的问题。0.9.3 收录此修复。模拟测试 113 项通过，见[复现与验证](history/2026-12-01-采集TLS异常.md)。线上实例仍待验证。

另有未提交的 `assets/brand/` 图标（待审）。

## 下一步

1. 等 0.9.3 自动发布完成，核对双架构镜像和固定 digest 的 Compose 附件，并记录发布结果。
2. 用户实机升级后观察问题历史中connect_timeout与timeout的比例，判断线路还是论坛响应；0.9.x之间无迁移可直接切换。0.8.x先完整备份（回退唯一依据）。部署和真实发送需用户另行授权或亲自执行。
3. WebDAV远程副本（暂缓）：先出简短方案请用户确认细则（上传是否加密、配置位置与字段、NAS保留份数、上传哪些类型、失败故障、从NAS恢复、测试连接），CI用模拟WebDAV服务。
4. 备份第三期升级前备份；程序日志待议；图标采用。
5. 本地累积期间CI不运行：大改动后可在本机跑相关容器检查（`docker build -t seekbell:candidate .`后`python3 scripts/check_{container,backup_container,release_container,proxy_container}.py seekbell:candidate --revision $(git rev-parse HEAD)`）；本机全量后端可用`uv run --frozen pytest -q -n auto`（约22秒）提前暴露时序问题。

## 授权

12-01 用户授权发布 0.9.3，使用 GitHub noreply 身份提交与合并。镜像由用户自行部署。后续改动先本地累积，发版时机由用户提出。

## 按需读取

- 备份：SPEC 6.5.3–6.5.5、BACKUP_RESTORE、ARCHITECTURE“备份重构第一期/第二期”“备份导入”、`backend/seekbell/{backup.py,services/backups.py,services/backup_schedule.py,api/backups.py}`、`frontend/src/{pages/BackupSettings.vue,components/BackupScheduleSettings.vue,components/BackupRestoreWizard.vue,backups.ts}`。
- 设置：SPEC 6.5.2、UI_DESIGN“系统设置六类”、`frontend/src/settings.ts`、`api/settings.py`。
- 数据页：SPEC 6.5.6、UI_DESIGN“数据页”、ARCHITECTURE“内容上限与自动回收”、`services/{retention,maintenance}.py`、`db/runtime.py`、`pages/RetentionSettings.vue`。
- 告警：SPEC 6.5.7、ARCHITECTURE“告警审查”、UI_DESIGN“告警页（2026-11-11美化重构）”、`services/{alerts,stalls}.py`、`pages/AlertsSettings.vue`。
- 运行中心与内容记录：UI_DESIGN“运行中心美化”、docs/plans/2026-11-09方案、pages/{Operations,OperationsStatus,Content}.vue、services/{operations,fault_guide,alerts,runtime}.py。
- 发布/实机：IMAGE_RELEASE正式发布段、ROADMAP当前阶段、ACCEPTANCE；图标见assets/brand/README.md。

# 采集引擎配置与部署指南（P0）

SeekBell 支持在单容器模块化单体架构下为每个内置监控网站独立选择采集引擎，同时支持为「社区热榜」配置独立引擎或跟随新帖采集引擎。

## 1. 支持的采集引擎

| 引擎 | 类型 | 默认状态 | 适用场景与边界 |
|---|---|---|---|
| **原生 HTTPX** | 内置 | 始终启用（默认） | 零额外依赖；保留 HTTP/2（LINUX DO）、连接复用、流式体积上限与共享请求预算。升级后所有网站与热榜默认继续使用 HTTPX。 |
| **外置 CloakBrowser（CDP）** | 外置服务 | 禁用 | SeekBell 通过 Playwright Async API 连接用户独立部署的官方 `cloakserve` CDP 服务。SeekBell 镜像不包含 Chromium、Xvfb 或 GeoIP 数据库。 |
| **外置 FlareSolverr** | 外置服务 | 禁用 | SeekBell 复用 HTTPX 调用用户独立部署的 FlareSolverr 官方 HTTP API（`GET /` 与 `POST /v1`）。 |

> [!NOTE]
> P0 阶段不包含失败时自动切换引擎、代理池轮换、自定义网页抓取或自动打码。切换采集引擎不会清空历史帖子、去重账本（`SeenPost` / `DeliveredPost`）、已建立基线、热榜缓存或访问退避状态。

## 2. Docker Compose 外置服务示例

将外置采集引擎部署在与 SeekBell 相同的自定义 Docker 内网（无需把外置引擎端口暴露到公网）：

```yaml
services:
  seekbell:
    image: ghcr.io/aspeternity/seekbell:<version-or-digest>
    restart: unless-stopped
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - seekbell-data:/data
    networks:
      - seekbell-net

  # 可选：外置 CloakBrowser（官方 cloakserve CDP 服务）
  cloakbrowser:
    image: <your-cloakbrowser-image>
    restart: unless-stopped
    # 仅在内部网络访问，不对外暴露 CDP 端口
    expose:
      - "9222"
    networks:
      - seekbell-net

  # 可选：外置 FlareSolverr
  flaresolverr:
    image: ghcr.io/flaresolverr/flaresolverr:latest
    restart: unless-stopped
    environment:
      - LOG_LEVEL=info
    expose:
      - "8191"
    networks:
      - seekbell-net

volumes:
  seekbell-data:

networks:
  seekbell-net:
```

## 3. Web 界面配置步骤

1. 进入 **系统设置 → 采集引擎**（`#/settings/collectors`）：
   - 查看原生 HTTPX、Playwright 客户端与外置服务的实时版本检测结果。
   - 启用并配置 **外置 CloakBrowser（CDP）** 或 **外置 FlareSolverr**，先点击 **测试连接** 验证连通性、版本与状态，再保存配置。
2. 进入 **监控网站 → 对应网站 → 查看配置**：
   - 在 **采集配置 → 采集引擎** 为该网站的新帖 RSS 选择引擎。
   - 在 **社区热榜 → 采集引擎** 选择 `跟随新帖采集引擎` 或独立的采集引擎。
3. 在 **运行中心** 查看各网站新帖采集、热榜与问题详情中的实际引擎、HTTP 状态码、总耗时/连接耗时/页面耗时、条目数、错误码与下次允许重试时间。

## 4. CloakBrowser 关键配置说明

### 4.1 服务地址与安全边界

- 仅支持 `http://` 或 `https://` 基础地址（如 `http://cloakbrowser:9222`），禁止在地址中附带用户名/密码、查询参数或锚点。
- SeekBell 通过 `GET /json/version`（启用 GeoIP 时附加 `?geoip=true`）获取 CDP WebSocket 地址，并校验其与已配置的 CDP 服务同主机，拒绝跨主机重定向。
- 每次采集任务使用独立的临时 `BrowserContext` 与 `Page`，任务结束、超时或取消时只清理自己创建的资源，绝不关闭其他客户端使用的共享浏览器或外部 Context。

### 4.2 GeoIP 地区配置与共享浏览器生效机制

- GeoIP 严格依据官方 `cloakserve` 协议在 `/json/version?geoip=true` 中传递，不虚构未受支持的环境变量。
- `cloakserve` 共享浏览器采用 **首次启动生效（first-launch wins）** 机制：当外部服务已有运行中的 `__default__` 共享浏览器进程时，修改 GeoIP 开关并保存**不会**立即改变运行中的浏览器地区配置。
- 点击 **测试连接** 时，SeekBell 会对比 `GET /` 返回的实际 `timezone` / `locale` 与 `idle_timeout`，明确显示：
  - **已生效** / **未启用**：实际运行状态与当前开关一致；
  - **共享浏览器配置不一致**：需等待外部 `cloakserve` 达到空闲回收时间（`idle_timeout`）或手动重启外部容器后重新测试确认；
  - **地址或 GeoIP 变更后待重测**：修改关键参数后会明确标记需重新测试。

### 4.3 超时与并发参数

| 参数 | 默认值 | 可配置范围 | 说明 |
|---|---:|---:|---|
| CloakBrowser 连接超时 | 10 秒 | 3–30 秒 | CDP 握手与连接超时，不得大于采集总超时。 |
| CloakBrowser 采集总超时 | 60 秒 | 10–120 秒 | 同一任务内排队等待、CDP 连接、页面加载与响应读取共享同一截止时间，避免多层超时叠加。 |
| CloakBrowser 最大任务并发 | 1 | 1–10 | 仅限制 SeekBell 同时发起的浏览器采集任务数，**不等同于**外部 Chromium 进程数或 CloakBrowser 授权并发名额。默认 1；提高并发属于高级配置，不承诺外部服务具备对应处理能力。 |
| FlareSolverr 采集总超时 | 60 秒 | 10–120 秒 | 作为 HTTP 预算与官方 `maxTimeout` 参数统一生效。 |

- 新帖采集、社区热榜与手动连接测试共享同一引擎的并发门禁；同时继续严格遵守站点级请求预算（如 LINUX DO 请求间隔、退避与 `Retry-After`）。
- 后台循环卡住监控（`StallWatch`）会自动依据当前活跃任务的采集总超时加上清理宽限期动态调整判定阈值，避免长耗时浏览器采集触发误报。

## 5. 禁用正在被引用的外置引擎

- 当存在网站新帖采集或社区热榜（含「跟随新帖采集引擎」）引用某个外置引擎时，在系统设置中关闭并保存该引擎会触发**受影响清单二次确认**。
- 确认禁用后：
  - **保留**所有网站和热榜的原有引擎选择，**不会**静默切回 HTTPX；
  - 受影响任务被明确标记为 `engine_disabled`（或 `engine_not_configured` / `engine_unavailable`），不再持续发起无效网络请求、不堆积重复失败记录或重复告警，也不清除历史与退避状态；
  - 重新启用引擎后，符合调度条件的采集与热榜刷新会自动恢复。

## 6. 升级与回退说明

- 本功能引入数据库迁移 **`0024_collection_engines`**（新增 `collector_engines`、`website_engine_settings`、`source_run_metrics` 三张表，并为 `source_probes`、`hotlist_snapshots` 增加诊断字段）。
- 升级前务必先通过系统设置或命令行创建完整备份。
- 如需回退到 schema `0023`（v0.9.3）或更早镜像，**不能**直接用旧镜像挂载已升级到 `0024` 的数据库卷，必须恢复对应的旧版本备份后再启动旧镜像。

# 采集引擎配置与部署指南（P0）

SeekBell 支持在单容器模块化单体架构下为每个内置监控网站独立选择采集引擎，同时支持为「社区热榜」配置独立引擎或跟随新帖采集引擎。

## 1. 支持的采集引擎

| 引擎 | 类型 | 默认状态 | 适用场景与边界 |
|---|---|---|---|
| **原生 HTTPX** | 内置 | 始终启用（默认） | 零额外依赖；保留 HTTP/2（LINUX DO）、连接复用、流式体积上限与共享请求预算。升级后所有网站与热榜默认继续使用 HTTPX。 |
| **外置 CloakBrowser（CDP）** | 外置服务 | 禁用 | SeekBell 通过 Playwright Async API 连接用户独立部署的官方 `cloakserve` CDP 服务。SeekBell 镜像不包含 Chromium、Xvfb 或 GeoIP 数据库。 |
| **外置 FlareSolverr** | 外置服务 | 禁用 | SeekBell 复用 HTTPX 调用用户独立部署的 FlareSolverr 官方 HTTP API（`GET /` 与 `POST /v1`）。 |

> [!NOTE]
> P0 阶段不包含失败时自动切换引擎、代理池轮换、自定义网页抓取或自动打码。切换采集引擎会清除本模块的本地故障与本地调度退避（仅独立保留服务端明确返回的 `Retry-After`），不会清空历史帖子、去重账本（`SeenPost` / `DeliveredPost`）、已建立基线或热榜缓存。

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

### 4.1 服务地址、安全边界与外置容器网络隔离要求

- 仅支持 `http://` 或 `https://` 基础地址（如 `http://cloakbrowser:9222`），禁止在地址中附带用户名/密码、查询参数或锚点。
- SeekBell 通过 `GET /json/version`（启用 GeoIP 时附加 `?geoip=true`）获取 CDP WebSocket 地址，并校验其与已配置的 CDP 服务同主机，拒绝跨主机重定向。
- 每次采集任务使用独立的临时 `BrowserContext`（`no_viewport=True`，不覆盖外置浏览器窗口/地区设置）与 `Page`，完整支持正常浏览器生命周期（在 `fetch_timeout` 总预算内自然完成 `load` / `networkidle`、同源跳转与异步 DOM 渲染，不因中间导航响应提前终止），以 HTTP 200 下实际提取到有效 RSS/JSON 数据作为采集成功标准；任务结束、超时或取消时保证先取消/回收子任务并只清理自己创建的资源，绝不关闭其他客户端使用的共享浏览器或外部 Context。
- **浏览器侧安全边界与体积限制**：
  - SeekBell 在 `BrowserContext` 级别执行 SSRF 防护与主框架同源限制：放行正常公网子资源与子框架，拒绝所有私网/回环/CGNAT/云元数据/单标签内部主机名、混淆数字 IP 及非 `http(s)` 协议，并拦截主框架跨源跳转。
  - 在完成主采集页创建并确立所有权后绑定弹窗监控，仅自动关闭非主页面的额外弹窗/新标签页（popup）。
  - 通过 CDP `Fetch.enable`（`Response` 阶段）在浏览器跟随 3xx `Location` 之前拦截跨主机/私网重定向，并结合 `Network.requestWillBeSent` 与重定向链复核兜底。
  - 响应体大小限制采用多层防御（`Content-Length` 响应头预检 + CDP `Network.enable` 资源缓冲上限 + `Network.dataReceived` 覆盖导航及 `response.body()` 阶段的尽最大努力流式提前中止 + `response.body()` 读取后权威字节数校验）；该机制**不是**外部 Chromium 进程内严格的零分配读前内存上限（与原生 HTTPX 的流式 `aiter_raw()` 字节截断不同，外部浏览器在页面/Context 中止完成前仍可能接收并缓存部分网络分块）。
- **外置容器网络隔离要求（部署必读）**：
  - 浏览器实际 DNS 解析与出站 TCP 连接发生在外部 `cloakbrowser` / `flaresolverr` 容器内，应用层 URL 校验无法替代网络层隔离（例如 DNS Rebinding 场景）。
  - 严禁将 CloakBrowser CDP（`9222`）或 FlareSolverr（`8191`）端口暴露到公网或不可信局域网，仅允许通过私有 Docker 内网供 SeekBell 访问。
  - 生产环境应在宿主机防火墙或容器网络策略中限制外置浏览器容器的出站访问，禁止访问宿主机、内网私网段（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`100.64.0.0/10`、`fc00::/7`）及云元数据地址（`169.254.169.254`、`fd00:ec2::254`）。

### 4.2 GeoIP 地区配置与共享浏览器生效机制

- GeoIP 严格依据官方 `cloakserve` 协议在 `/json/version?geoip=true` 中传递，不虚构未受支持的环境变量。
- `cloakserve` 共享浏览器采用 **首次启动生效（first-launch wins）** 机制：当外部服务已有运行中的 `__default__` 共享浏览器进程时，修改 GeoIP 开关并保存**不会**立即改变运行中的浏览器地区配置。
- 点击 **测试连接** 时，SeekBell 会结合检测前后的 `GET /` 状态（是否由本次请求新启动共享浏览器、服务端是否返回显式 `geoip` 布尔标记，以及实际 `timezone` / `locale` 与 `idle_timeout`）谨慎判定并显示：
  - **已生效** / **未启用**：服务端返回了明确的 `geoip` 状态，或本次检测新启动共享浏览器且实际配置与当前开关一致；
  - **共享浏览器配置不一致**：需等待外部 `cloakserve` 达到空闲回收时间（`idle_timeout`）或手动重启外部容器后重新测试确认；
  - **无法确认是否生效（`unverified`）**：共享浏览器在检测前已在运行且服务端未返回明确 `geoip` 标记时，不将静态容器默认时区/语言误判为 GeoIP 已生效，提示结合实际时区/语言或在空闲回收后重测；
  - **地址或 GeoIP 变更后待重测**：修改关键参数后会明确标记需重新测试。

### 4.3 超时与并发参数

| 参数 | 默认值 | 可配置范围 | 说明 |
|---|---:|---:|---|
| CloakBrowser 连接超时 | 10 秒 | 3–30 秒 | CDP 地址发现（`/json/version`）、Playwright 驱动启动与 CDP 连接握手严格共享同一连接阶段截止时间，且不得大于采集总超时。 |
| CloakBrowser 采集总超时 | 60 秒 | 10–120 秒 | 同一任务内排队等待、CDP 连接、页面加载与响应读取共享同一截止时间，避免多层超时叠加。 |
| CloakBrowser 最大任务并发 | 1 | 1–10 | 仅限制 SeekBell 同时发起的浏览器采集任务数，**不等同于**外部 Chromium 进程数或 CloakBrowser 授权并发名额。默认 1；提高并发属于高级配置，不承诺外部服务具备对应处理能力。 |
| FlareSolverr 采集总超时 | 60 秒 | 10–120 秒 | 作为 HTTP 预算与官方 `maxTimeout` 参数统一生效。 |

- 新帖采集、社区热榜与手动连接测试共享同一引擎的并发门禁；当并发名额已满返回 `browser_busy` 时，SeekBell 将其视为临时资源竞争延后重试，**不计入**采集故障失败次数、不拉长退避、不触发异常告警。
- 继续严格遵守站点级请求预算（如 LINUX DO 请求间隔、退避与 `Retry-After`）。
- 后台循环卡住监控（`StallWatch`）会自动依据当前活跃任务的采集总超时加上清理宽限期动态调整判定阈值，避免长耗时浏览器采集触发误报。

## 5. 禁用正在被引用的外置引擎

- 当存在网站新帖采集或社区热榜（含「跟随新帖采集引擎」）引用某个外置引擎时，在系统设置中关闭并保存该引擎会触发**受影响清单二次确认**。
- 确认禁用后：
  - **保留**所有网站和热榜的原有引擎选择，**不会**静默切回 HTTPX；
  - 受影响任务被明确标记为 `engine_disabled`（或 `engine_not_configured` / `engine_unavailable`），不再持续发起无效网络请求、不堆积重复失败记录或重复告警；
  - 配置不可用状态与原有访问退避状态相互独立，禁用及重新启用不会清除已有的访问退避记录或历史缓存；
  - 若网站的新帖引擎被禁用，但社区热榜配置为独立且可用的引擎，热榜仍可正常刷新（不受新帖优先策略阻塞）；
  - 重新启用引擎后，符合调度条件的采集与热榜刷新会自动恢复。

## 6. 连接测试、运行状态重置、实机验收与升级回退说明

- **新帖与热榜连接测试**：网站配置抽屉内分别提供官方 RSS 连接测试与社区热榜连接测试（支持 `跟随新帖采集引擎` 解析），复用正式抓取与解析链路，展示已保存引擎、未保存草稿提醒、外置服务连通状态、HTTP 状态码、分阶段耗时、数据格式与有效条目数，不影响正式采集、历史记录、去重账本或热榜缓存。
- **连接测试冷却与重置策略**：全站手动 RSS 与热榜连接测试统一采用按站独立的 **2 秒本地防连点冷却**，仅受 2 秒冷却与服务端明确返回的 `Retry-After` 约束。切换新帖/热榜实际采集引擎或通过运行中心各站独立的 **「重置运行状态」** 操作后，SeekBell 会开启新运行周期（清零当前失败次数、清除本模块本地故障与本地调度退避、将旧活动故障归档为 `已归档` 且不伪造恢复告警，仅独立保留服务端明确返回的 `Retry-After` 至到期）。热榜在保留旧缓存供展示的同时，会于正常请求预算允许时立即安排新周期首次验证，不再被动等待旧缓存刷新间隔到期。
- **现有 Docker 环境验证官方持证 CloakBrowser 步骤**（注：官方持证 `cloakserve` 尚未在开发环境中实机联调，需在您的持证 Docker 环境验收）：
  1. 在现有 Portainer Stack / Docker Compose 同内网中确认已部署持证的 `cloakhq/cloakbrowser`（`cloakserve`，使用您自有 `CLOAKBROWSER_LICENSE_KEY`，仅暴露内网 `9222` 端口，不向公网开放）。
  2. 先备份现有 SeekBell 数据卷，再切换至 RC.2 候选镜像并确认健康检查与迁移 `0025_runtime_state_cycles` 正常完成。
  3. 进入 **系统设置 → 采集引擎**：填写内网 CDP 地址（如 `http://cloakbrowser:9222`），点击 **测试连接** 确认服务连通性、浏览器版本与 GeoIP 状态后保存。
  4. 进入 **监控网站 → 对应网站配置**：将新帖（及按需将热榜或设为 `跟随新帖`）切至 CloakBrowser 并保存；确认旧故障已归档且状态进入待验证，随后分别执行 **官方 RSS 连接测试** 与 **热榜连接测试**，核对 HTTP 状态、CDP 连接耗时、页面耗时、数据格式与有效条目数。
  5. 在 **运行中心** 观察后台自动采集与热榜刷新状态，并验证手动 **「重置运行状态」**、独立 `Retry-After` 保护与双模式移除行为。
- **数据库迁移与回退**：
  - `0024_collection_engines`：新增 `collector_engines`、`website_engine_settings`、`source_run_metrics` 及探测/热榜引擎诊断字段。
  - `0025_runtime_state_cycles`：新增 `hotlist_runtime_states`、`hotlist_probes`，为 `source_states` / `source_run_metrics` / `source_probes` 增加运行代次字段，为 `website_request_states` 拆分结构化退避/冷却/限流列，并扩展 `system_events` 支持 `closed` 故障归档。
- 升级前务必先通过系统设置或命令行创建完整备份。
- 如需回退到 schema `0024`（`v0.10.0-rc.1`）或更早镜像，**不能**直接用旧镜像挂载已升级到 `0025` 的数据库卷，必须恢复对应的旧版本备份后再启动旧镜像。

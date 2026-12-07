import { expect, test } from '@playwright/test'
import { selectChoice } from '../select'

const credentials = { username: 'collector_admin', password: 'Synthetic-Collectors-2026' }

let cookies: Awaited<
  ReturnType<import('@playwright/test').APIRequestContext['storageState']>
>['cookies']

test.beforeAll(async ({ request }) => {
  const auth = await (await request.get('/api/auth/status')).json()
  const response = await request.post(auth.initialized ? '/api/auth/login' : '/api/auth/setup', {
    headers: { 'X-CSRF-Token': auth.csrf },
    data: credentials,
  })
  expect(response.ok()).toBe(true)
  cookies = (await request.storageState()).cookies
})

test.beforeEach(async ({ page }) => {
  await page.context().addCookies(cookies)
  await page.route('**/*', (route) => {
    if (new URL(route.request().url()).hostname !== '127.0.0.1')
      throw new Error('Unexpected external request')
    return route.continue()
  })
})

test('collector settings, website dual selectors, two-step disable and operations diagnostics', async ({
  page,
}, info) => {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))

  // Ensure a clean starting point across desktop + mobile projects sharing the smoke server
  const csrf = (await (await page.request.get('/api/auth/status')).json()).csrf
  const current = await (await page.request.get('/api/manage/collectors')).json()
  const wsBefore = await (await page.request.get('/api/manage/workspace')).json()
  for (const site of wsBefore.websites) {
    await page.request.put('/api/manage/websites/' + site.id, {
      headers: { 'X-CSRF-Token': csrf },
      data: {
        enabled: false,
        interval: site.interval,
        engine_id: 'httpx',
        hotlist: { mode: 'recommended', intervals: {}, engine_id: 'httpx' },
      },
    })
  }
  for (const eng of current.engines) {
    if (eng.builtin) continue
    await page.request.put('/api/manage/collectors/' + eng.id, {
      headers: { 'X-CSRF-Token': csrf },
      data: {
        enabled: false,
        config:
          eng.id === 'cloakbrowser'
            ? {
                cdp_url: '',
                geoip: false,
                connect_timeout: 10,
                fetch_timeout: 60,
                max_concurrency: 1,
              }
            : { url: '', fetch_timeout: 60 },
        revision: eng.revision,
        confirm_disable: true,
      },
    })
  }

  // 1. Open 系统设置 -> 采集引擎 and verify all three engine cards + live client versions
  await page.goto('/#/settings/collectors')
  await expect(page.getByRole('heading', { name: '原生 HTTPX', exact: true })).toBeVisible()
  await expect(
    page.getByRole('heading', { name: '外置 CloakBrowser（CDP）', exact: true }),
  ).toBeVisible()
  await expect(page.getByRole('heading', { name: '外置 FlareSolverr', exact: true })).toBeVisible()

  const payload = await (await page.request.get('/api/manage/collectors')).json()
  expect(payload.components.httpx.version).toBeTruthy()
  expect(payload.components.playwright.version).toBeTruthy()
  await expect(page.getByText(payload.components.playwright.version, { exact: true })).toBeVisible()

  // 2. Client-side validation: connect_timeout > fetch_timeout
  await page.getByLabel('启用外置 CloakBrowser 引擎').click()
  await page.getByLabel('CDP 服务地址').fill('http://cloak.internal:9222')
  await page.getByLabel('连接超时').fill('25')
  await page.getByLabel('采集总超时').first().fill('20')
  await page.getByRole('button', { name: '保存 CloakBrowser 配置', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('连接超时不能大于采集总超时')

  // Fix values, enable GeoIP, and verify unsaved changes guard
  await page.getByLabel('连接超时').fill('8')
  await page.getByLabel('采集总超时').first().fill('45')
  await page.getByLabel('最大任务并发').fill('2')
  await page.getByLabel('启用 CloakBrowser GeoIP 地区配置').click()

  // Leaving while dirty triggers confirm dialog
  await page
    .getByRole('navigation', { name: '设置分类', exact: true })
    .getByRole('button', { name: '通用', exact: true })
    .click()
  await expect(page.getByRole('dialog')).toContainText('尚未保存')
  await page
    .getByRole('dialog')
    .getByRole('button', { name: /继续|取消/ })
    .click()

  // Save CloakBrowser and verify persistence across reload
  await page.getByRole('button', { name: '保存 CloakBrowser 配置', exact: true }).click()
  await expect(
    page.getByRole('status').filter({ hasText: 'CloakBrowser 配置已保存' }),
  ).toBeVisible()

  // Test connection with mocked GeoIP mismatch response
  await page.route('**/api/manage/collectors/cloakbrowser/test', (route) =>
    route.fulfill({
      status: 200,
      json: {
        persisted: false,
        engine: null,
        components: null,
        result: {
          status: 'ok',
          checked_at: Math.floor(Date.now() / 1000),
          duration_ms: 215,
          error_code: null,
          service_version: '0.6.4',
          browser_version: 'Chrome/158.0.8127.36',
          client_version: payload.components.playwright.version,
          geoip_requested: true,
          geoip_status: 'mismatch',
          actual_timezone: null,
          actual_locale: null,
          idle_timeout: 300,
          shared_browser_running: true,
          config_changed: false,
        },
      },
    }),
  )
  await page
    .locator('section')
    .filter({ hasText: '外置 CloakBrowser（CDP）' })
    .getByRole('button', { name: '测试连接', exact: true })
    .click()
  await expect(page.getByText('CloakBrowser 连接正常')).toBeVisible()
  await expect(page.getByText('共享浏览器配置不一致')).toBeVisible()
  await expect(page.getByText('Chrome/158.0.8127.36')).toBeVisible()
  await page.unroute('**/api/manage/collectors/cloakbrowser/test')

  // Save FlareSolverr config (trailing /v1 normalized by backend)
  await page.getByLabel('启用外置 FlareSolverr 引擎').click()
  await page.getByLabel('服务地址', { exact: true }).fill('http://flaresolverr.internal:8191/v1')
  await page.getByLabel('采集总超时').nth(1).fill('50')
  await page.getByRole('button', { name: '保存 FlareSolverr 配置', exact: true }).click()
  await expect(
    page.getByRole('status').filter({ hasText: 'FlareSolverr 配置已保存' }),
  ).toBeVisible()
  await expect(page.getByLabel('服务地址', { exact: true })).toHaveValue(
    'http://flaresolverr.internal:8191',
  )

  await page.screenshot({ path: info.outputPath('collectors-settings.png'), fullPage: true })

  // 3. Add NodeSeek if absent, configure dual selectors (RSS = CloakBrowser, Hotlist = follow)
  await page.goto('/#/websites')
  const hasNodeSeek = await page.locator('.website-card').filter({ hasText: 'NodeSeek' }).count()
  if (!hasNodeSeek) {
    await page
      .getByRole('button', { name: /添加.*网站/ })
      .first()
      .click()
    await page.getByRole('button', { name: '添加 NodeSeek', exact: true }).click()
  }
  const nsCard = page.locator('.website-card').filter({ hasText: 'NodeSeek' })
  await expect(nsCard).toContainText('HTTPX')
  await nsCard.getByRole('button', { name: '查看 NodeSeek 配置', exact: true }).click()

  await selectChoice(
    page.getByRole('combobox', { name: '新帖采集引擎', exact: true }),
    'cloakbrowser',
  )
  await selectChoice(page.getByRole('combobox', { name: '热榜采集引擎', exact: true }), 'follow')
  await page.getByRole('button', { name: '保存设置', exact: true }).click()
  await expect(page.locator('.website-drawer-footer')).toContainText('设置已保存')
  await page.getByRole('button', { name: '关闭', exact: true }).click()
  await expect(nsCard).toContainText('CloakBrowser')

  // Enable NodeSeek so operations center displays its active source row
  await nsCard.getByRole('switch', { name: 'NodeSeek 采集启用状态' }).click()
  await expect(nsCard).toContainText('已启用')

  // 4. Two-step confirmation when disabling referenced CloakBrowser
  await page.goto('/#/settings/collectors')
  await expect(page.getByText('NodeSeek（新帖采集、社区热榜（跟随新帖））')).toBeVisible()
  await page.getByLabel('启用外置 CloakBrowser 引擎').click()
  await page.getByRole('button', { name: '保存 CloakBrowser 配置', exact: true }).click()

  const confirmDialog = page.getByRole('dialog')
  await expect(confirmDialog).toContainText('确认禁用外置 CloakBrowser')
  await expect(confirmDialog).toContainText('NodeSeek（新帖采集、社区热榜（跟随新帖））')
  await expect(confirmDialog).toContainText('不会自动更改网站或热榜引擎设置')
  await confirmDialog.getByRole('button', { name: '确认禁用', exact: true }).click()
  await expect(
    page.getByRole('status').filter({ hasText: 'CloakBrowser 配置已保存' }),
  ).toBeVisible()

  // 5. Verify website card + drawer preserve CloakBrowser selection and clearly flag unavailable
  await page.goto('/#/websites')
  await expect(nsCard).toContainText('CloakBrowser · 不可用')
  await nsCard.getByRole('button', { name: '查看 NodeSeek 配置', exact: true }).click()
  await expect(page.getByText('当前所选引擎「外置 CloakBrowser」不可用（已禁用）')).toBeVisible()
  await expect(
    page.getByText('当前热榜实际引擎「外置 CloakBrowser」不可用（已禁用）'),
  ).toBeVisible()
  await page.getByRole('button', { name: '关闭', exact: true }).click()

  // 6. Verify Operations Center displays engine badge & blocked diagnostic status
  await page.goto('/#/operations/status')
  await expect(page.locator('#ops-panel-sources')).toContainText('NodeSeek')
  await expect(page.locator('#ops-panel-sources')).toContainText('CloakBrowser')
  await expect(page.locator('#ops-panel-sources')).toContainText('engine_disabled')

  // 7. Mobile narrow viewport overflow check (320px and 390px)
  for (const width of [320, 390]) {
    await page.setViewportSize({ width, height: 844 })
    for (const routePath of ['/#/settings/collectors', '/#/websites', '/#/operations/status']) {
      await page.goto(routePath)
      await expect(page.locator('h1')).toBeVisible()
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
        routePath + ' overflow at ' + width,
      ).toBe(true)
    }
  }

  expect(errors).toEqual([])
})

test('rc2 connection tests, draft warnings, manual runtime reset and two-mode website removal', async ({
  page,
}) => {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))

  const csrf = (await (await page.request.get('/api/auth/status')).json()).csrf
  const headers = { 'X-CSRF-Token': csrf }

  // Ensure NodeSeek is installed with HTTPX and FlareSolverr is enabled as an alternative engine
  const collectorsPayload = await (await page.request.get('/api/manage/collectors')).json()
  const flare = collectorsPayload.engines.find((e: { id: string }) => e.id === 'flaresolverr')
  await page.request.put('/api/manage/collectors/flaresolverr', {
    headers,
    data: {
      enabled: true,
      config: { url: 'http://flaresolverr.internal:8191', fetch_timeout: 50 },
      revision: flare.revision,
    },
  })

  const ws0 = await (await page.request.get('/api/manage/workspace')).json()
  if (!ws0.websites.some((w: { id: string }) => w.id === 'nodeseek')) {
    const added = await page.request.post('/api/manage/websites', {
      headers,
      data: { adapter_id: 'nodeseek' },
    })
    expect(added.ok()).toBe(true)
  }
  await page.request.put('/api/manage/websites/nodeseek', {
    headers,
    data: {
      enabled: true,
      interval: 60,
      engine_id: 'httpx',
      hotlist: { mode: 'recommended', intervals: {}, engine_id: 'follow' },
    },
  })

  // 1. Open NodeSeek drawer: draft warning + independent Hotlist connection test
  await page.goto('/#/websites')
  await page
    .locator('.website-card')
    .filter({ hasText: 'NodeSeek' })
    .getByRole('button', { name: '查看 NodeSeek 配置', exact: true })
    .click()
  const drawer = page.locator('.website-drawer')
  await expect(drawer).toBeVisible()

  // Selecting FlareSolverr without saving displays unsaved draft notices in both RSS & Hotlist test sections
  await selectChoice(
    page.getByRole('combobox', { name: '新帖采集引擎', exact: true }),
    'flaresolverr',
  )
  await expect(drawer.locator('.connection-draft-warn')).toContainText('未保存的引擎修改')
  await expect(drawer.locator('.hotlist-draft-warn')).toContainText('草稿尚未保存')

  // Revert draft back to saved HTTPX
  await selectChoice(page.getByRole('combobox', { name: '新帖采集引擎', exact: true }), 'httpx')
  await expect(drawer.locator('.connection-draft-warn')).toHaveCount(0)

  // Wait if a previous run triggered manual throttle
  const prevHotlist = await (
    await page.request.get('/api/manage/websites/nodeseek/hotlist-connection-test?period=hot')
  ).json()
  if (prevHotlist?.next_attempt_at) {
    await expect
      .poll(() => Date.now() / 1000, { timeout: 15000 })
      .toBeGreaterThan(prevHotlist.next_attempt_at)
  }

  // Trigger real Hotlist connection test via synthetic_hotlists
  await drawer.getByRole('button', { name: '测试热榜连接', exact: true }).click()
  const hotlistConfirm = page.getByRole('dialog', { name: /测试 NodeSeek .*热榜连接？/ })
  await expect(hotlistConfirm).toContainText('原生 HTTPX')
  await expect(hotlistConfirm).toContainText('跟随新帖')
  await expect(hotlistConfirm).toContainText('不影响正式热榜缓存')
  await hotlistConfirm.getByRole('button', { name: '确认测试热榜', exact: true }).click()
  await expect(drawer.locator('.hotlist-test-box')).toContainText('热榜连接与解析成功')
  await expect(drawer.locator('.hotlist-test-box')).toContainText('有效榜单条目 12 条')
  await expect(drawer.locator('.hotlist-test-box')).toContainText('JSON')

  // Switch saved engine to FlareSolverr and verify previous HTTPX hotlist probe is isolated as old-cycle history
  await selectChoice(
    page.getByRole('combobox', { name: '新帖采集引擎', exact: true }),
    'flaresolverr',
  )
  await drawer.getByRole('button', { name: '保存设置', exact: true }).click()
  await expect(drawer.locator('.website-drawer-footer')).toContainText('设置已保存')
  await expect(drawer.locator('.hotlist-history summary')).toContainText('历史测试（旧周期')

  // Switch back to HTTPX so runtime stays healthy
  await selectChoice(page.getByRole('combobox', { name: '新帖采集引擎', exact: true }), 'httpx')
  await drawer.getByRole('button', { name: '保存设置', exact: true }).click()
  await expect(drawer.locator('.website-drawer-footer')).toContainText('设置已保存')
  await drawer.getByRole('button', { name: '关闭', exact: true }).click()

  // 2. Operations Center: independent RSS & Hotlist manual runtime reset
  await page.goto('/#/operations/status')
  await expect(page.locator('#ops-panel-sources')).toContainText('NodeSeek')
  const sourceRow = page.locator('#ops-panel-sources .ops-row').filter({ hasText: 'NodeSeek' })
  if (
    (await sourceRow.locator('.ops-toggle').isVisible()) &&
    !(await sourceRow.evaluate((el) => el.classList.contains('open')))
  ) {
    await sourceRow.locator('.ops-toggle').click()
  }
  await sourceRow.getByRole('button', { name: '重置运行状态', exact: true }).click()
  const resetSourceDialog = page.getByRole('dialog', { name: '重置「NodeSeek」的新帖运行状态？' })
  await expect(resetSourceDialog).toContainText('清零当前连续失败次数')
  await expect(resetSourceDialog).toContainText('保留所有网站配置')
  await resetSourceDialog.getByRole('button', { name: '确认重置状态', exact: true }).click()
  await expect(page.getByRole('status')).toContainText('已重置「NodeSeek」新帖运行状态')

  // Switch to Hotlists tab and reset hotlist runtime state
  await page.locator('#ops-tab-hotlists').click()
  const hotlistRow = page.locator('#ops-panel-hotlists .ops-row').filter({ hasText: 'NodeSeek' })
  await expect(hotlistRow).toBeVisible()
  if (
    (await hotlistRow.locator('.ops-toggle').isVisible()) &&
    !(await hotlistRow.evaluate((el) => el.classList.contains('open')))
  ) {
    await hotlistRow.locator('.ops-toggle').click()
  }
  await hotlistRow.getByRole('button', { name: '重置运行状态', exact: true }).click()
  const resetHotlistDialog = page.getByRole('dialog', {
    name: '重置「NodeSeek」的社区热榜运行状态？',
  })
  await expect(resetHotlistDialog).toContainText('保留已有热榜缓存')
  await resetHotlistDialog.getByRole('button', { name: '确认重置热榜状态', exact: true }).click()
  await expect(page.getByRole('status')).toContainText('已重置「NodeSeek」热榜运行状态')

  // 3. Two-mode WebsiteRemoveDialog: Option A (default keep data) + Option B (purge data)
  await page.goto('/#/websites')
  await page
    .locator('.website-card')
    .filter({ hasText: 'NodeSeek' })
    .getByRole('button', { name: '查看 NodeSeek 配置', exact: true })
    .click()
  await drawer.getByRole('button', { name: '移除网站', exact: true }).click()
  const removeDialog = page.getByRole('dialog', { name: '移除 NodeSeek？' })
  await expect(removeDialog).toBeVisible()
  await expect(removeDialog.locator('input[value="keep_data"]')).toBeChecked()
  await removeDialog.getByRole('button', { name: '确认移除', exact: true }).click()
  await expect(page.locator('.website-card').filter({ hasText: 'NodeSeek' })).toHaveCount(0)

  // Re-add NodeSeek and test Option B (delete data with mandatory preview & checkbox guard)
  const readded = await page.request.post('/api/manage/websites', {
    headers,
    data: { adapter_id: 'nodeseek' },
  })
  expect(readded.ok()).toBe(true)
  await page.reload()
  await page
    .locator('.website-card')
    .filter({ hasText: 'NodeSeek' })
    .getByRole('button', { name: '查看 NodeSeek 配置', exact: true })
    .click()
  await drawer.getByRole('button', { name: '移除网站', exact: true }).click()
  await expect(removeDialog).toBeVisible()
  await removeDialog.locator('input[value="delete_data"]').check()
  await expect(removeDialog.getByRole('list', { name: '待删除数据统计' })).toBeVisible()
  const purgeBtn = removeDialog.getByRole('button', { name: '确认移除并删除数据', exact: true })
  await expect(purgeBtn).toBeDisabled()
  await removeDialog.locator('.remove-confirm-check input[type="checkbox"]').check()
  await expect(purgeBtn).toBeEnabled()
  await purgeBtn.click()
  await expect(page.locator('.website-card').filter({ hasText: 'NodeSeek' })).toHaveCount(0)

  // Restore NodeSeek for clean subsequent project execution
  const restored = await page.request.post('/api/manage/websites', {
    headers,
    data: { adapter_id: 'nodeseek' },
  })
  expect(restored.ok()).toBe(true)
  expect(errors).toEqual([])
})

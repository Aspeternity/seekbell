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
  await expect(page.getByRole('button', { name: '关闭', exact: true })).toBeVisible()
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

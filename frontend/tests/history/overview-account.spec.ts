import { expect, test } from '@playwright/test'
const credentials = { username: 'history_admin', password: 'Synthetic-History-2026' }
test('real overview and administrator forms preserve records and rotate sessions', async ({
  page,
  playwright,
}, info) => {
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.route('**/*', (route) => {
    if (new URL(route.request().url()).hostname !== '127.0.0.1')
      throw new Error('Unexpected external request')
    return route.continue()
  })
  await page.goto('/')
  const initialized = (await (await page.request.get('/api/auth/status')).json()).initialized
  await page.getByLabel('管理员用户名').fill(credentials.username)
  await page
    .getByLabel(initialized ? '密码' : '设置密码', { exact: true })
    .fill(credentials.password)
  if (!initialized) await page.getByLabel('确认密码', { exact: true }).fill(credentials.password)
  await page
    .getByRole('button', { name: initialized ? '登录工作空间' : '创建管理员并进入' })
    .click()
  await expect(page.getByRole('button', { name: '新建任务', exact: true })).toHaveCount(0)
  await expect(page.getByTestId('overview-matches')).toContainText('24条')
  await expect(page.getByTestId('overview-delivered')).toContainText('2次')
  await expect(page.getByTestId('overview-attention')).toContainText('1次')
  await expect(page.getByTestId('overview-attention')).toContainText('需关注')
  await expect(page.getByRole('button', { name: '查看待关注的投递', exact: true })).toBeVisible()
  await expect(
    page.getByText('后台采集与通知发送尚未启动。已启用的配置不会自动执行。'),
  ).toBeVisible()
  await expect(page.locator('.collection-card .collection-health')).toHaveText('已暂停')
  await expect(page.locator('.collection-card .source-data dd').first()).toContainText('10/19')
  await expect(page.locator('.activity-row')).toHaveCount(5)
  await expect(page.locator('.activity-row').first()).toContainText('摘要关注')
  await page.getByRole('button', { name: '7 天', exact: true }).click()
  await expect(page.locator('.chart-point')).toHaveCount(7)
  await expect(page.getByTestId('overview-matches')).toContainText('24条')
  await page.route(
    '**/api/manage/overview?*',
    (route) =>
      route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: '合成统计故障' }),
      }),
    { times: 1 },
  )
  await page.getByRole('button', { name: '刷新概览', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('合成统计故障')
  await expect(page.locator('.stats-grid')).toHaveCount(1)
  await expect(page.getByRole('alert')).toContainText('刷新失败，当前显示上次结果。')
  await page.getByRole('button', { name: '重新加载', exact: true }).click()
  await expect(page.getByTestId('overview-matches')).toContainText('24条')
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  await page.setViewportSize(
    info.project.name === 'mobile' ? { width: 390, height: 844 } : { width: 1440, height: 1000 },
  )
  await page.screenshot({ path: info.outputPath('overview.png'), fullPage: true })
  await page.locator('.activity-row').first().click()
  await expect(page.getByRole('heading', { name: '命中依据' })).toBeVisible()
  await page.goto('/#/settings/account')
  // The username and the password are separate forms, each with its own current password.
  const rename = page.getByRole('form', { name: '修改用户名', exact: true })
  const secret = page.getByRole('form', { name: '修改密码', exact: true })
  const current = secret.getByLabel('当前密码', { exact: true })
  await expect(rename.getByLabel('管理员用户名')).toHaveValue(credentials.username)
  await secret.getByLabel('新密码', { exact: true }).fill('Synthetic-Updated-2026')
  await secret.getByLabel('确认新密码', { exact: true }).fill('Synthetic-Different-2026')
  await current.fill(credentials.password)
  await secret.getByRole('button', { name: '更新密码', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('两次输入的新密码不一致')
  await page.goto('/#/operations/content')
  await expect(page.getByRole('dialog')).toContainText('尚未保存')
  await page.getByRole('button', { name: '继续编辑', exact: true }).click()
  await expect(current).toHaveValue(credentials.password)
  // Exercise the full change once; mobile checks the same form, layout and guard.
  if (info.project.name === 'desktop') {
    const other = await playwright.request.newContext({ baseURL: 'http://127.0.0.1:8012' })
    try {
      const preauth = await (await other.get('/api/auth/status')).json()
      const login = await other.post('/api/auth/login', {
        data: credentials,
        headers: { 'X-CSRF-Token': preauth.csrf },
      })
      expect(login.ok()).toBe(true)
      await secret.getByLabel('确认新密码', { exact: true }).fill('Synthetic-Updated-2026')
      await current.fill('Synthetic-Incorrect-2026')
      await secret.getByRole('button', { name: '更新密码', exact: true }).click()
      await expect(page.getByRole('alert')).toContainText('当前密码不正确')
      await expect(secret.getByLabel('新密码', { exact: true })).toHaveValue(
        'Synthetic-Updated-2026',
      )
      await current.fill(credentials.password)
      await secret.getByRole('button', { name: '更新密码', exact: true }).click()
      await expect(page.getByRole('status').filter({ hasText: '密码已更新' })).toBeVisible()
      await expect(current).toHaveValue('')
      await expect(secret.getByLabel('新密码', { exact: true })).toHaveValue('')
      expect((await other.get('/api/manage/workspace')).status()).toBe(401)
      // A second mutation before reload requires the fresh CSRF and the new password.
      await rename.getByLabel('管理员用户名').fill('updated_admin')
      await rename.getByLabel('当前密码', { exact: true }).fill('Synthetic-Updated-2026')
      await rename.getByRole('button', { name: '更新用户名', exact: true }).click()
      await expect(page.getByRole('status').filter({ hasText: '用户名已更新' })).toBeVisible()
      await expect(page.locator('.profile')).toContainText('updated_admin')
      // Put the fixture account back in one request, as the endpoint still allows.
      const fresh = await (await page.request.get('/api/auth/status')).json()
      expect(
        (
          await page.request.put('/api/auth/administrator', {
            headers: { 'X-CSRF-Token': fresh.csrf },
            data: {
              username: credentials.username,
              current_password: 'Synthetic-Updated-2026',
              new_password: credentials.password,
            },
          })
        ).ok(),
      ).toBe(true)
      await page.reload()
      await expect(rename.getByLabel('管理员用户名')).toHaveValue(credentials.username)
      expect((await (await page.request.get('/api/manage/history/posts')).json()).total).toBe(27)
      await page.screenshot({ path: info.outputPath('administrator.png'), fullPage: true })
      await page
        .locator('#main-content')
        .getByRole('button', { name: '退出登录', exact: true })
        .click()
      await expect(page.getByRole('button', { name: '登录工作空间' })).toBeVisible()
      await page.getByLabel('管理员用户名').fill(credentials.username)
      await page.getByLabel('密码', { exact: true }).fill(credentials.password)
      await page.getByRole('button', { name: '登录工作空间' }).click()
      await expect(page.getByTestId('overview-matches')).toContainText('24条')
    } finally {
      await other.dispose()
    }
  } else {
    await page.screenshot({ path: info.outputPath('administrator.png'), fullPage: true })
  }
  expect(
    await page.evaluate(() =>
      Object.keys(localStorage).filter((key) => key.startsWith('seekbell')),
    ),
  ).toEqual([])
  expect(errors).toEqual([])
})

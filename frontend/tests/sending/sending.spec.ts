import { expect, test } from '@playwright/test'
const credentials = { username: 'sending_admin', password: 'Synthetic-Sending-2026' }
test('target tests confirm intent, recover lost responses, remove manual resend and auto-acknowledge failed deliveries', async ({
  page,
}, info) => {
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.addInitScript(() =>
    Object.defineProperty(Crypto.prototype, 'randomUUID', { value: undefined, configurable: true }),
  )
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
  await expect(page.locator('.sidebar')).toBeAttached()
  const csrf = (await (await page.request.get('/api/auth/status')).json()).csrf
  const headers = { 'X-CSRF-Token': csrf }
  const workspace = await (await page.request.get('/api/manage/workspace')).json()
  const created = await page.request.post('/api/manage/targets', {
    headers,
    data: {
      name: '合成未知 ' + info.project.name,
      kind: 'webhook',
      enabled: false,
      config: { url: 'https://receiver.example.test/synthetic-private-sending-value' },
    },
  })
  expect(created.ok()).toBe(true)
  const targetId = (await created.json()).id
  const beforeTests = (await (await page.request.get('/api/manage/history/tests')).json()).total
  await page.goto('/#/notifications/targets')
  await page.reload()
  const card = page
    .locator('.notification-card')
    .filter({ hasText: '合成未知 ' + info.project.name })
  await card.getByRole('button', { name: '测试', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('暂停目标也可测试')
  expect((await (await page.request.get('/api/manage/history/tests')).json()).total).toBe(
    beforeTests,
  )
  const bodies: any[] = []
  await page.route(
    '**/api/manage/targets/' + targetId + '/test',
    async (route) => {
      bodies.push(route.request().postDataJSON())
      await route.fetch()
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: '合成响应丢失，请查询本次操作' }),
      })
    },
    { times: 1 },
  )
  await page.getByRole('button', { name: '确认发送测试消息', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('合成响应丢失')
  await page.route(
    '**/api/manage/targets/' + targetId + '/test',
    (route) => {
      bodies.push(route.request().postDataJSON())
      return route.continue()
    },
    { times: 1 },
  )
  await page.getByRole('button', { name: '查询或重试本次操作', exact: true }).click()
  await expect(page.getByRole('status').filter({ hasText: '结果未知' })).toBeVisible()
  expect(bodies).toHaveLength(2)
  expect(bodies[0].request_id).toBe(bodies[1].request_id)
  expect((await (await page.request.get('/api/manage/history/tests')).json()).total).toBe(
    beforeTests + 1,
  )
  await page.screenshot({ path: info.outputPath('test-unknown.png'), fullPage: true })
  await page.getByRole('button', { name: '查看记录', exact: true }).click()
  await expect(page.getByRole('heading', { name: '目标测试详情' })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading', { name: '目标测试详情' })).toBeVisible()

  // Revision conflict still blocks stale target test previews.
  const current = workspace.targets[0]
  const update = async (name: string) =>
    page.request.put('/api/manage/targets/' + current.id, {
      headers,
      data: { name, kind: current.kind, enabled: true, config: {} },
    })
  expect((await update('合成成功当前目标')).ok()).toBe(true)
  await page.goto('/#/notifications/targets')
  await page.reload()
  const primaryCard = page.locator('.notification-card').filter({ hasText: '合成成功当前目标' })
  await primaryCard.getByRole('button', { name: '测试', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('合成成功当前目标')
  expect((await update('合成成功最新配置')).ok()).toBe(true)
  await page.getByRole('button', { name: '确认发送测试消息', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('目标配置已改变')
  await page.getByRole('button', { name: '取消', exact: true }).click()

  // Manual resend endpoints and UI are completely removed.
  expect((await page.request.get('/api/manage/history/manual')).status()).toBe(404)
  const deliveries = await (
    await page.request.get('/api/manage/history/deliveries?status=sent')
  ).json()
  const sentItem = deliveries.items[0]
  expect(
    (await page.request.get('/api/manage/deliveries/' + sentItem.id + '/resend-preview')).status(),
  ).toBe(404)
  await page.goto('/#/operations/deliveries/' + sentItem.id)
  await expect(page.getByRole('heading', { name: '投递详情', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '手动重发' })).toHaveCount(0)
  await expect(page.getByRole('link', { name: '打开原帖 ↗' }).first()).toBeVisible()

  // Exercise the full real attention-inbox -> auto-acknowledge flow once on desktop.
  if (info.project.name === 'desktop') {
    await page.goto('/#/')
    await expect(page.getByTestId('overview-attention')).toContainText('1次')
    await expect(page.getByTestId('overview-attention')).toContainText('需关注')
    await page.getByRole('button', { name: '查看待关注的投递', exact: true }).click()
    await expect(page).toHaveURL(/#\/operations\/deliveries\?status=attention$/)
    await expect(page.locator('.attention-banner')).toContainText('近 7 天有 1 条失败投递待关注')
    await expect(page.locator('.delivery-row')).toHaveCount(1)
    await expect(page.locator('.delivery-row').first()).toContainText('失败')
    await expect(
      page.locator('.delivery-row').first().getByRole('link', { name: '原帖 ↗' }),
    ).toBeVisible()
    await expect(
      page.locator('.delivery-row').first().getByRole('button', { name: '已知晓', exact: true }),
    ).toBeVisible()
    await page.screenshot({ path: info.outputPath('attention-inbox.png'), fullPage: true })

    // Opening the failed delivery detail auto-acknowledges it while preserving status='failed'.
    const ackRequest = page.waitForResponse(
      (res) => res.url().includes('/acknowledge') && res.request().method() === 'POST',
    )
    await page.locator('.delivery-row').first().locator('.task-title').click()
    await ackRequest
    await expect(page.getByRole('heading', { name: '投递详情', exact: true })).toBeVisible()
    await expect(page.locator('.reading-panel').first()).toContainText('已知晓时间')
    await expect(page.locator('.reading-panel').first()).toContainText('失败')

    // Overview now clears to 0次 + 正常.
    await page.goto('/#/')
    await expect(page.getByTestId('overview-attention')).toContainText('0次')
    await expect(page.getByTestId('overview-attention')).toContainText('正常')
    await expect(page.getByRole('button', { name: '查看运行中心的通知记录' })).toBeVisible()
    await page.screenshot({ path: info.outputPath('overview-cleared.png'), fullPage: true })

    // Failed history remains intact, while attention inbox is now empty.
    const attentionAfter = await (
      await page.request.get('/api/manage/history/deliveries?status=attention')
    ).json()
    expect(attentionAfter.total).toBe(0)
    expect(attentionAfter.unacknowledged_failed).toBe(0)
    const failedAfter = await (
      await page.request.get('/api/manage/history/deliveries?status=failed')
    ).json()
    expect(failedAfter.total).toBe(1)
    expect(failedAfter.items[0].acknowledged_at).not.toBeNull()
  }

  expect((await (await page.request.get('/api/manage/history/deliveries')).json()).total).toBe(24)
  expect(
    (await (await page.request.get('/api/manage/overview?range=7d')).json()).window.delivered,
  ).toBe(2)
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  expect(errors).toEqual([])
})

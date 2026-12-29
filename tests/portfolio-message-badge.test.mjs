import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html = readFileSync(new URL('../portfolio/panel.html', import.meta.url), 'utf8')

test('message bell signals new and due prompts once, ignoring a stale badge fetch after a reply', async t => {
  const dom = new JSDOM(html, { runScripts: 'outside-only', pretendToBeVisual: true })
  const w = dom.window
  t.after(() => w.close())
  const $ = w.$ = selector => w.document.querySelector(selector)
  const view = w.document.createElement('section')
  view.id = 'messageCenter'
  view.hidden = true
  w.document.body.append(view)
  let opens = 0
  w.portfolioResearch = { openMessages: () => { opens++ } }
  w.root = '/private/'
  const requests = []
  w.api = (path, body, signal) => new Promise(resolve => requests.push({ path, body, signal, resolve }))
  w.eval(Array.from(w.document.scripts).find(s => s.textContent.includes('window.portfolioMessageBadge=')).textContent)
  const bell = $('#messagesToggle'), badge = $('#messagesBadge'), notice = $('#messagesNotice')
  assert.equal(requests.length, 1)
  assert.equal(requests[0].path, 'messages/badge')
  assert.equal(requests[0].body, null)
  const initial = { pending: 1, now: 100, latestId: 2, reminder: 0 }
  requests[0].resolve(initial)
  await setImmediate()
  assert.equal(badge.textContent, '1')
  assert.equal(badge.hidden, false)
  assert.match(bell.title, /待回复/)
  assert.equal(notice.hidden, false)
  notice.click()
  assert.equal(opens, 1)
  assert.equal(notice.hidden, true)
  const { refresh, update } = w.portfolioMessageBadge
  update(initial)
  assert.equal(notice.hidden, true)
  const late = refresh()
  update({ ...initial, now: 102, pending: 0 })
  assert.equal(requests[1].signal.aborted, true)
  requests[1].resolve(initial)
  await late
  assert.equal(badge.hidden, true)
  update({ ...initial, now: 402, reminder: 402 })
  assert.match(notice.textContent, /稍后提醒已到/)
  assert.equal(notice.hidden, false)
  bell.click()
  assert.equal(opens, 2)
  update({ ...initial, now: 403, reminder: 402 })
  assert.equal(notice.hidden, true)
  view.hidden = false
  update({ ...initial, now: 404, pending: 2, latestId: 3 })
  assert.equal(notice.hidden, true)
  assert.equal(badge.textContent, '2')
  view.hidden = true
  const exit = { ...initial, now: 405, latestId: 3, exitUnread: 1, exitLatestId: 5, pendingExits: 1 }
  update(exit)
  assert.equal(badge.textContent, '1') // same research triggered a buy and a sell
  assert.match(bell.title, /卖出提醒未读.*待回复/)
  assert.match(notice.textContent, /模拟卖出提醒未读.*买入待回复/)
  notice.click()
  assert.equal(opens, 3)
  update({ ...exit, now: 406 })
  assert.equal(notice.hidden, true)
  update({ ...exit, pending: 0, pendingExits: 0, exitLatestId: 6, now: 407 })
  assert.equal(badge.hidden, false)
  assert.equal(notice.hidden, false)
  assert.match(notice.textContent, /卖出提醒/)
  update({ ...exit, pending: 0, pendingExits: 0, exitUnread: 0, exitLatestId: 0, now: 408 })
  assert.equal(notice.hidden, true)
  assert.equal(badge.hidden, true)
})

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
})

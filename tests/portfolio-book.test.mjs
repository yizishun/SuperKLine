import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html = readFileSync(new URL('../portfolio/panel.html', import.meta.url), 'utf8')

function quote(symbol) {
  return {
    symbol, name: '测试', previous: 10, last: 10.01, digits: 2,
    asks: Array.from({ length: 5 }, (_, i) => ({ price: 10.01 + i / 100, lots: i + 1 })),
    bids: Array.from({ length: 5 }, (_, i) => ({ price: 10 - i / 100, lots: i + 1 })),
    source: '测试源', status: '盘中快照', as_of: '2025-01-10 10:00:00', refresh_after: 3,
  }
}

test('portfolio book ignores old replies, retains only same-symbol snapshots and pauses when closed', async t => {
  const requests = []
  const dom = new JSDOM(html, {
    url: 'https://example.invalid/' + 'a'.repeat(32) + '/',
    pretendToBeVisual: true, runScripts: 'outside-only',
  })
  const w = dom.window
  t.after(() => w.close())
  w.matchMedia = () => ({ matches: true })
  const response = data => ({ ok: true, json: async () => data })
  w.fetch = async (url, options) => {
    if (url.endsWith('/sources')) return response({ auto: '自动' })
    if (url.endsWith('/accounts')) return response([{ id: 'demo', name: '测试', enabled: true, items: [] }])
    assert.match(url, /\/book\?symbol=/)
    return new Promise(resolve => requests.push({ resolve, signal: options.signal }))
  }
  const $ = selector => w.document.querySelector(selector)
  w.eval($('script').textContent)
  await setImmediate()
  assert.equal(requests.length, 0)
  const old = '000001.XSHE', current = '600519.XSHG'
  w.highlight(old)
  w.highlight(current)
  assert.equal(requests[0].signal.aborted, true)
  requests[1].resolve(response(quote(current)))
  await setImmediate()
  requests[0].resolve(response(quote(old)))
  await setImmediate()
  assert.match($('#bookName').textContent, /600519/)
  assert.equal($('#asks tr:first-child th').textContent, '卖五')
  assert.equal($('#bids tr:first-child th').textContent, '买一')
  assert.equal($('#spread').textContent, '0.01')
  $('#reloadBook').click()
  requests[2].resolve({ ok: false, status: 502, json: async () => ({ error: '暂时无法获取五档盘口' }) })
  await setImmediate()
  assert.equal($('#bookStatus').textContent, '上次快照')
  assert.equal($('#bookData').hidden, false)
  $('#closeBook').click()
  w.highlight(old)
  assert.equal(requests.length, 3)
  assert.equal($('#bookData').hidden, true)
  $('#bookToggle').click()
  assert.equal(requests.length, 4)
  w.highlight('000001.XSHG')
  assert.equal(requests[3].signal.aborted, true)
  assert.equal($('#book').hidden, true)
  assert.equal($('#bookToggle').disabled, true)
  w.highlight('399006.XSHE')
  w.highlight('100.HSI')
  assert.equal(requests.length, 4)
  w.highlight('000001.XSHE')
  assert.equal(requests.length, 5)
  assert.equal($('#book').hidden, false)
  $('#closeBook').click()
  assert.equal(requests[4].signal.aborted, true)
})

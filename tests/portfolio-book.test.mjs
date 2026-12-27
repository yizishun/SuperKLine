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
    if (url.endsWith('/event-badges')) return response({ ok:true, unread:0, pending:0 })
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

test('foreign quotes follow chart selection, preserve mainland source, and use actual depth and units', async t => {
  const dom = new JSDOM(html, {
    url: 'https://example.invalid/' + 'b'.repeat(32) + '/',
    pretendToBeVisual: true, runScripts: 'outside-only',
  })
  const w = dom.window
  t.after(() => w.close())
  w.matchMedia = () => ({ matches: true })
  const requests = []
  const response = data => ({ ok: true, json: async () => data })
  const $ = selector => w.document.querySelector(selector)
  w.fetch = async url => {
    if (url.endsWith('/sources')) return response({ auto: '自动', tencent: '腾讯行情' })
    if (url.endsWith('/event-badges')) return response({ ok:true, unread:0, pending:0 })
    if (url.endsWith('/accounts')) return response([{ id: 'demo', name: '测试', enabled: true, items: [] }])
    requests.push(url)
    const symbol = new URL(url, w.location.href).searchParams.get('symbol')
    if (symbol === 'TEST.US') return {ok: false, status: 401, json: async () => ({error: '连接富途'})}
    const value = quote(symbol)
    if (symbol.endsWith('.XSHE')) return response(value)
    const hk = symbol.endsWith('.HK')
    value.depth = hk ? 10 : 1
    value.unit = '股'
    value.book_as_of = '2025-01-10 10:01:00'
    value.zone_label = hk ? '香港时间' : '美东时间'
    value.currency = hk ? 'HKD' : 'USD'
    value.asks = Array.from({ length: value.depth }, (_, i) => ({ price: 11 + i / 100, lots: i + 1 }))
    value.bids = value.asks.map(v => ({...v, price: 20 - v.price}))
    if (hk) value.bids[2] = null
    return response(value)
  }
  w.eval($('script').textContent)
  await setImmediate()
  $('#source').value = 'tencent'
  w.highlight('09888.HK')
  await setImmediate()
  assert.equal($('#source').hidden, true)
  assert.equal($('#futuSource').hidden, false)
  assert.equal($('#asks tr:first-child th').textContent, '卖十')
  assert.equal($('#bids tr:last-child th').textContent, '买十')
  assert.equal($('#bids tr:nth-child(3)').textContent, '买三——')
  assert.equal($('#bids tr:nth-child(4) th').textContent, '买四')
  assert.equal($('#bids tr:nth-child(4) td:last-child').textContent, '4')
  assert.match($('#bookTime').textContent, /香港时间.*报价.*盘口/s)
  assert.match($('#book thead').textContent, /挂单量（股）/)
  $('#depthToggle').click()
  assert.equal($('#asks tr:first-child th').textContent, '卖五')
  w.highlight('BIDU.US')
  await setImmediate()
  assert.equal($('#depthToggle').hidden, true)
  assert.equal(w.document.querySelectorAll('#bids tr').length, 1)
  assert.match($('#bookTime').textContent, /美东时间/)
  $('#closeBook').click()
  await setImmediate()
  assert.match(requests.at(-1), /quote_only=1/)
  w.highlight('TEST.US')
  await setImmediate()
  assert.equal($('#connectFutu').hidden, false)
  w.highlight('000001.XSHE')
  $('#bookToggle').click()
  await setImmediate()
  assert.equal($('#futuSource').hidden, true)
  assert.equal($('#source').hidden, false)
  assert.equal($('#source').value, 'tencent')
  assert.match($('#book thead').textContent, /挂单量（手）/)
  assert.equal($('#asks tr:first-child th').textContent, '卖五')
})

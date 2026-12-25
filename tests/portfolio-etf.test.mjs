import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const fragment = readFileSync(new URL('../portfolio/etf.html', import.meta.url), 'utf8')
test('ETF view identifies shortened names, sorts without moving missing values up and ignores late responses', async t => {
  const dom = new JSDOM('<head>' + fragment + '</head><body><button id="securityTabCompany"></button><section></section></body>',
    { runScripts:'outside-only', pretendToBeVisual:true })
  const w = dom.window
  t.after(() => w.close())
  const panel = w.document.querySelector('section')
  const requests = []
  let symbol = '600000.XSHG', opened
  function sync() {
    return w.portfolioEtf.sync(panel, symbol, '示例简称', 'company', 'zh')
  }
  Object.assign(w, {
    __FT_KLINE_APP__: { action: (name, args) => new Promise(resolve => requests.push({name, args, resolve})) },
    renderSecurityWorkspace:sync, reportSize(){}, dismissActivityNotice(){}, workspaceTabForSymbol(){},
    reloadIconMarkup:()=>'', escapeHtml:s=>String(s).replaceAll('<','&lt;'), insightEmptyMarkup:s=>s,
    openTickerSymbolChart:async id=>{opened=id},
  })
  w.eval(w.document.querySelector('script').textContent)
  assert.equal(sync(), false)
  assert.equal(requests.length, 0)
  symbol = '159919.XSHE'
  sync()
  assert.equal(requests[0].name, 'etf_profile')
  requests[0].resolve({ok:true, etf:true})
  await setImmediate()
  assert.equal(w.document.querySelector('button').textContent, 'ETF分析')
  assert.equal(requests[1].name, 'etf_components')
  const rows = [
    {symbol:'600000.XSHG', name:'A', weight:8, change:-3, contribution:-0.24},
    {symbol:'000001.XSHE', name:'B', weight:6, change:2, contribution:0.12},
    {symbol:'000002.XSHE', name:'<img>', weight:null, change:null, contribution:null},
  ]
  requests[1].resolve({ok:true, daily:true, rows, date:'2025-01-10', source:'示例', refresh_after:60})
  await setImmediate()
  const order = () => Array.from(panel.querySelectorAll('tbody tr'), tr=>tr.dataset.stock)
  assert.deepEqual(order(), rows.map(r=>r.symbol))
  assert.equal(panel.querySelector('img'), null)
  panel.querySelector('[data-sort=contribution]').click()
  assert.equal(order()[0], rows[1].symbol)
  panel.querySelector('tbody button').click()
  assert.equal(opened, rows[1].symbol)
  panel.querySelector('[data-sort=contribution]').click()
  assert.deepEqual(order(), rows.map(r=>r.symbol))
  panel.querySelector('[data-refresh]').click()
  symbol = '600000.XSHG'
  assert.equal(sync(), false)
  panel.textContent = '公司'
  requests[2].resolve({ok:true, rows})
  await setImmediate()
  assert.equal(panel.textContent, '公司')
  assert.equal(w.portfolioEtf.active, false)
})

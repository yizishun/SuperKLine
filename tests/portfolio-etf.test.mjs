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

const comparison = readFileSync(new URL('../portfolio/overlap.html', import.meta.url), 'utf8')
const baseSymbol = '510330.XSHG'
const peerSymbol = '159919.XSHE'
const extraSymbol = '588000.XSHG'
const stock = (symbol, weight) => ({symbol, weight, name:'股票'})
const data = (rows, daily=true) => ({
  ok:true, name:'沪深300ETF', daily, date:daily?'2025-01-10':'2024-12-31',
  source:'示例', rows, refresh_after:10,
})
async function mountComparison(t, {held, directory, snapshots}) {
  const dom = new JSDOM('<head>' + fragment + comparison + '</head><body><button id="securityTabCompany"></button><section></section></body>',
    {runScripts:'outside-only', pretendToBeVisual:true})
  const w = dom.window
  t.after(() => w.close())
  const panel = w.document.querySelector('section')
  const sync = () => w.portfolioEtf.sync(panel, baseSymbol, '沪深300ETF', 'company', 'zh')
  const calls = []
  Object.assign(w, {
    __FT_KLINE_APP__: {action: async (name,args) => {
      calls.push([name,args.symbol])
      if (name === 'etf_profile') return {ok:true, etf:true}
      if (name === 'etf_peers') return {ok:true,items:held}
      if (name === 'etf_directory') return {ok:!!directory,items:directory}
      if (name === 'etf_components') return snapshots[args.symbol]
      throw Error(name)
    }},
    renderSecurityWorkspace:sync, reportSize(){}, dismissActivityNotice(){},
    reloadIconMarkup:()=>'', escapeHtml:s=>String(s).replaceAll('<','&lt;'), insightEmptyMarkup:s=>s,
  })
  for(const script of w.document.querySelectorAll('script')) w.eval(script.textContent)
  sync()
  const find = selector => panel.querySelector(selector)
  find('[data-etf-tab="overlap"]').click() // The initial component request is still pending.
  await setImmediate()
  const input = find('input')
  const search = async q => {
    input.focus()
    input.value=q
    input.dispatchEvent(new w.Event('input'))
    await setImmediate()
  }
  return {panel, find, search, calls}
}

test('overlap sums minimum weights, keeps missing weights unknown and searches outside the account', async t => {
  const base = {symbol:baseSymbol,name:'基准ETF'}
  const peer = {symbol:peerSymbol,name:'另一个ETF'}
  const extra = {symbol:extraSymbol,name:'科创50ETF'}
  const a='600000.XSHG', b='000001.XSHE', c='600001.XSHG'
  const {panel,find,search,calls} = await mountComparison(t,{
    held:[base,peer], directory:[base,peer,extra],
    snapshots:{
      [baseSymbol]:data([stock(a,5),stock(b,2),stock(c,null)]),
      [peerSymbol]:data([stock(b,8),stock(a,3),stock(c,4)]),
      [extraSymbol]:data([stock('688001.XSHG',10)],false),
    },
  })
  assert.equal(panel.querySelectorAll('[data-peer]').length,1)
  assert.equal(find('[data-peer] b').textContent,'5.00%')
  assert.equal(find('[data-peer] .etf-limited').textContent,'部分')
  find('[data-peer] button').click()
  assert.equal(panel.querySelectorAll('.etf-details tbody tr').length,3)
  assert.equal(find('.etf-details tbody tr:last-child td:last-child').textContent,'—')
  assert.equal(calls.filter(([n,id])=>n==='etf_components' && id===baseSymbol).length,1)
  await search('ETF')
  assert.equal(panel.querySelectorAll('[data-pick]').length,1)
  await search('科创')
  find('[data-pick]').click()
  await setImmediate()
  assert.equal(find('tr.open b').textContent,'—')
  assert.match(find('.etf-details').textContent,/未见共同/)
  assert.match(find('tr.open').textContent,/临时对比/)
  await search('588000')
  assert.equal(find('[data-pick]'),null)
  find('[data-remove]').click()
  assert.equal(panel.querySelectorAll('[data-peer]').length,1)
  find('[data-etf-tab="stocks"]').click()
  await setImmediate()
  assert.equal(panel.querySelectorAll('[data-stock]').length,3)
})

test('a six-digit code works without the directory or other holdings and a removed comparison stays removed', async t => {
  let resolve
  const pending = new Promise(done=>{resolve=done})
  const {panel,find,search,calls} = await mountComparison(t,{
    held:[], snapshots:{[baseSymbol]:data([stock('600000.XSHG',8)]), [extraSymbol]:pending},
  })
  assert.match(panel.textContent,/没有其他可对比/)
  await search('588000')
  find('[data-pick]').click()
  assert.equal(calls.at(-1)[1],extraSymbol)
  find('[data-remove]').click()
  resolve(data([stock('600000.XSHG',5)]))
  await setImmediate()
  assert.equal(find('[data-peer]'),null)
})

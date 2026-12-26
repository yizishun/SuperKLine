import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const source = ['fundamentals','ownership','foreign_funds','company'].map(name => readFileSync(new URL('../portfolio/'+name+'.html', import.meta.url), 'utf8')).join('')
function app(t) {
  const dom = new JSDOM('<head>' + source + '</head><body><section></section></body>', {runScripts:'outside-only'})
  const w = dom.window
  t.after(() => w.close())
  const panel = w.document.querySelector('section')
  const requests = []
  Object.assign(w, {
    __FT_KLINE_APP__: {action: (action, args) => new Promise(resolve => requests.push({action, args, resolve}))},
    portfolioEtf: {sync: (_, symbol) => symbol === '510300.XSHG'},
    portfolioForeign: symbol => /\.(US|HK)$/.test(symbol),
    dismissActivityNotice(){}, reportSize(){}, insightEmptyMarkup:s=>s, reloadIconMarkup:()=>'',
    escapeHtml:s=>String(s).replaceAll('<','&lt;'),
  })
  for (const script of w.document.querySelectorAll('script')) w.eval(script.textContent)
  return {w, panel, requests, find: selector=>panel.querySelector(selector),
    sync:(symbol,tab='company')=>w.portfolioSecurity.sync(panel,symbol,'示例',tab,'zh',null)}
}
function sample(symbol) {
  return {ok:true, symbol, profile:{name:'示例公司',business:'<img>',listed:'2020-01-02'},
    caps:{date:'2025-01-08',total:1000000000}, business:{groups:{
      product:{date:'2024-12-31',rows:[{name:'甲',share:.8,amount:200000000,margin:null},{name:'乙',share:.2,amount:50000000,margin:0}]},
      region:{date:'2024-06-30',rows:[{name:'境内',share:.9,amount:30000000,margin:.7}]},
    }}}
}

test('profile loads only for visible mainland companies, never reuses late data across symbols',async t=>{
  const {panel,requests,find,sync} = app(t)
  assert.equal(sync('510300.XSHG'),true)
  assert.equal(sync('000001.XSHG'),false)
  assert.equal(sync('600000.XSHG','chart'),false)
  assert.equal(requests.length,0)
  sync('600000.XSHG')
  sync('000001.XSHE')
  requests[1].resolve(sample('000001.XSHE'))
  await setImmediate()
  requests[0].resolve({...sample('600000.XSHG'),profile:{name:'旧公司'}})
  await setImmediate()
  assert.equal(find('h3').textContent,'示例公司')
  assert.equal(find('img'),null)
  assert.match(panel.textContent,/10.00亿/)
  assert.equal(find('.segment-ring strong').textContent,'80.00%')
  assert.equal(find('tbody tr td:last-child').textContent,'—')
  assert.equal(find('tbody tr:last-child td:last-child').textContent,'0.00%')
  find('[data-kind=region]').click()
  assert.match(find('.segment-head').textContent,/2024-06-30/)
  assert.equal(find('.segment-ring strong').textContent,'90.00%')
  find('[data-issuer-refresh]').click()
  assert.equal(requests[2].args.refresh,true)
  requests[2].resolve({ok:false})
  await setImmediate()
  assert.match(panel.textContent,/更新失败/)
  assert.equal(find('.segment-ring strong').textContent,'90.00%')
})

test('invalid share totals keep the table and suppress a misleading chart',async t=>{
  const {requests,find,sync} = app(t)
  const symbol = '600000.XSHG'
  sync(symbol)
  const data = sample(symbol)
  data.business.groups.product.rows[0].share = 1.3
  requests[0].resolve(data)
  await setImmediate()
  assert.equal(find('.segment-ring'),null)
  assert.match(find('tbody').textContent,/130.00%/)
})

test('reports are lazy, preserve annual comparisons and do not overwrite valuation on late responses',async t=>{
  const {requests,find,sync,panel} = app(t)
  const symbol = '600000.XSHG'
  sync(symbol)
  assert.equal(requests.length,1)
  find('[data-issuer-page=financials]').click()
  find('[data-issuer-page=valuation]').click()
  assert.deepEqual(requests.map(r=>r.action),['company_overview','company_financials','company_valuation'])
  const annual = [{date:'2023-12-31',revenue:100,roe:6},{date:'2024-12-31',revenue:120,roe:5}]
  requests[1].resolve({ok:true,symbol,reports:{annual,quarterly:[{date:'2024-12-31',revenue:40}],cumulative:annual}})
  requests[0].resolve(sample(symbol))
  await setImmediate()
  assert.equal(find('.fund-scroll'),null)
  assert.equal(find('.issuer-facts'),null)
  find('[data-issuer-page=financials]').click()
  assert.equal(requests.length,3)
  assert.match(find('.fund-info').textContent,/\+20.00%/)
  find('[data-series=roe] button').click()
  assert.match(find('.fund-info').textContent,/-1.00 个百分点/)
  find('[data-range=quarterly]').click()
  assert.equal(find('[data-series=roe]'),null)
  assert.equal(find('.chosen').dataset.series,'revenue')
  assert.equal(find('.fund-graph rect')!==null,true)
  assert.match(panel.textContent,/2024Q4/)
  find('[data-issuer-refresh]').click()
  assert.equal(requests[3].action,'company_financials')
  assert.equal(requests[3].args.refresh,true)
})

test('valuation compares positive daily multiples in the selected period and keeps unavailable ratios blank',async t=>{
  const {requests,find,sync,panel} = app(t)
  const symbol = '600000.XSHG'
  sync(symbol)
  find('[data-issuer-page=valuation]').click()
  const points = [{date:'2021-01-01',pe:20},{date:'2024-04-01',pe:-10},{date:'2024-12-12',pe:4},{date:'2025-01-01',pe:8}]
  requests[1].resolve({ok:true,symbol,history:{date:'2025-01-01',industry:'<img>',points},failed:['dividends']})
  await setImmediate()
  assert.equal(find('img'),null)
  assert.match(find('[data-series=pe]').textContent,/66.67%/)
  assert.match(find('.issuer-notice').textContent,/分红暂时不可用/)
  assert.match(find('.fund-info').textContent,/3 个交易日/)
  find('[data-range="1"]').click()
  assert.match(find('[data-series=pe]').textContent,/100.00%/)
  assert.match(find('.fund-info').textContent,/6.00× · 2 个交易日/)
  find('[data-series=pb] button').click()
  assert.match(panel.textContent,/暂无可绘制/)
  assert.equal(find('.fund-graph svg'),null)
  assert.equal(find('.fund-dividend strong').textContent,'—')
})

test('shareholder tabs distinguish total and float percentages and keep dated counts', async t=>{
  const {requests,find,sync} = app(t)
  const symbol = '600000.XSHG'
  sync(symbol)
  find('[data-issuer-page=ownership]').click()
  const leader = {name:'<img>',shares:3000,ratio:15,rank:1,change:'新进'}
  requests[1].resolve({ok:true,symbol,ownership:{
    date:'2024-09-30',freeDate:'2024-06-30',top:[leader],free:[{...leader,ratio:38,change:-150}],
    counts:[{date:'2024-06-30',count:800},{date:'2024-09-30',count:900,change:12.5}]}})
  await setImmediate()
  assert.equal(find('img'),null)
  assert.match(find('[data-latest]').textContent,/900/)
  find('[data-count]').focus()
  assert.match(find('[data-latest]').textContent,/800/)
  assert.match(find('.owner-table').textContent,/15.00%/)
  assert.match(find('.owner-table').textContent,/新进/)
  find('[data-group=free]').click()
  assert.match(find('.owner-title').textContent,/2024-06-30/)
  assert.match(find('.owner-table').textContent,/38.00%/)
  assert.match(find('.owner-table').textContent,/-150/)
  assert.equal(requests.length,2)
})

test('related funds search, page, sort and match held codes locally without sending the portfolio', async t=>{
  const {requests,find,sync,panel} = app(t)
  const symbol = '600000.XSHG'
  sync(symbol)
  find('[data-issuer-page=related]').click()
  const rows = Array.from({length:12},(_,i)=>({
    symbol:(510001+i)+'.XSHG',name:'示例ETF<img>'+i,weight:i||null,shares:100-i,value:1000+i}))
  assert.deepEqual(requests.map(r=>r.action),['company_overview','company_related','etf_peers'])
  assert.deepEqual(Object.keys(requests[1].args).sort(),['refresh','symbol'])
  requests[2].resolve({ok:true,items:[{symbol:rows[3].symbol}]})
  requests[1].resolve({ok:true,symbol,related:{date:'2024-09-30',rows}})
  await setImmediate()
  assert.equal(find('img'),null)
  assert.equal(find('[data-related]').dataset.related,rows.at(-1).symbol)
  assert.equal(panel.querySelectorAll('[data-related]').length,10)
  find('[data-step="1"]').click()
  assert.equal(panel.querySelectorAll('[data-related]').length,2)
  find('[data-order=shares]').click()
  assert.equal(find('[data-related]').dataset.related,rows[0].symbol)
  find('[data-group=held]').click()
  assert.equal(panel.querySelectorAll('[data-related]').length,1)
  assert.equal(find('[data-related]').dataset.related,rows[3].symbol)
  const search = find('.related-head input')
  search.value = '510001'
  search.oninput()
  assert.equal(find('[data-related]'),null)
  find('[data-group=all]').click()
  assert.equal(find('[data-related]').dataset.related,rows[0].symbol)
  assert.equal(requests.length,3)
})

test('HK and US companies have five pages, separated listing and reporting currencies and no mainland fallback',async t=>{
  const {requests,find,panel,sync} = app(t)
  assert.equal(sync('09888.HK','chart'),false)
  assert.equal(requests.length,0)
  const symbol = '09888.HK'
  sync(symbol)
  assert.equal(requests[0].action,'foreign_company')
  assert.equal(requests[0].args.page,'overview')
  assert.equal(panel.querySelectorAll('[data-issuer-page]').length,5)
  assert.ok(find('[data-issuer-page=ownership]'))
  const data = sample(symbol)
  data.caps.currency = 'HKD'
  data.profile.employees = 900
  Object.assign(data.business.groups.product,{currency:'CNY',period:'2024财年年报'})
  requests[0].resolve({...data,page:'overview'})
  await setImmediate()
  assert.match(find('.issuer-facts').textContent,/10.00亿 HKD/)
  assert.match(find('.segment-head').textContent,/2024财年年报 · 2024-12-31 · CNY/)
  assert.doesNotMatch(panel.textContent,/A股|十大股东|员工/)
  assert.equal(find('img'),null)
  find('[data-issuer-page=financials]').click()
  sync('DEMO.US')
  requests[1].resolve({ok:true,symbol,page:'financials',currency:'CNY',reports:{annual:[{date:'2024-12-31',revenue:80}]}})
  requests[2].resolve({ok:true,symbol:'DEMO.US',page:'overview',nonEquity:true})
  await setImmediate()
  assert.equal(find('[data-issuer-page]'),null)
  assert.match(panel.textContent,/没有适用的上市公司财报/)
  sync('600000.XSHG')
  assert.equal(requests[3].action,'company_overview')
  assert.equal(panel.querySelectorAll('[data-issuer-page]').length,5)
})

test('foreign financials compare fiscal periods, keep rates in points, and omit missing quarters',async t=>{
  const {requests,find,panel,sync} = app(t)
  const symbol = 'DEMO.US'
  sync(symbol)
  find('[data-issuer-page=financials]').click()
  const annual = [{date:'2024-09-28',label:'2024FY',revenue:100,netMargin:10},
    {date:'2025-09-27',label:'2025FY',previousDate:'2024-09-28',revenue:110,netMargin:11}]
  requests[1].resolve({ok:true,symbol,page:'financials',currency:'USD',reports:{annual,cumulative:annual}})
  await setImmediate()
  assert.match(find('.fund-info').textContent,/2025财年.*\+10.00%.*2025-09-27.*USD/)
  assert.equal(find('[data-range=quarterly]'),null)
  assert.equal(find('[data-series=cash]'),null)
  find('[data-series=netMargin] button').click()
  assert.match(find('.fund-info').textContent,/\+1.00 个百分点/)
  assert.doesNotMatch(panel.textContent,/人民币/)
  assert.ok(find('.fund-graph svg'))
  find('[data-issuer-refresh]').click()
  assert.equal(requests[2].args.refresh,true)
  requests[2].resolve({ok:false,symbol,page:'financials'})
  await setImmediate()
  assert.match(panel.textContent,/更新失败/)
  assert.match(find('.fund-info').textContent,/USD/)
})

test('valuation uses Futu industry averages, available multiples and per-share trading currency',async t=>{
  const {requests,find,sync,panel} = app(t)
  const symbol='DEMO.US'
  sync(symbol)
  find('[data-issuer-page=valuation]').click()
  const points=[{date:'2023-02-01',pb:-2},{date:'2024-01-10',pb:4},{date:'2025-01-10',pb:2,platePb:3}]
  requests[1].resolve({ok:true,symbol,page:'valuation',failed:['pe'],caps:{date:'2025-01-10',currency:'USD',yieldPct:1.2,dividend:2},
    history:{date:'2025-01-10',plateName:'<img>',points,failed:['pe']}})
  await setImmediate()
  assert.equal(find('img'),null)
  assert.equal(find('[data-series=pe]'),null)
  assert.match(find('.issuer-notice').textContent,/PE暂时不可用/)
  assert.match(find('[data-series=pb]').textContent,/50.00%.*3.00×/)
  assert.match(find('.fund-dividend').textContent,/1\.20%.*2\.00 USD/s)
  assert.match(panel.textContent,/行业均值/)
  assert.match(panel.textContent,/曲线断开/)
  assert.doesNotMatch(panel.textContent,/同行中位|MRQ|TTM|东方财富/)
  find('[data-range="1"]').click()
  assert.match(find('[data-series=pb]').textContent,/100.00%/)
})

test('reported interests can overlap and institutional disclosures have their own dates',async t=>{
  const {panel,requests,sync,find}=app(t)
  const symbol='TEST.US'
  sync(symbol)
  find('[data-issuer-page=ownership]').click()
  assert.equal(requests[1].args.page,'ownership')
  const holder={name:'Test<img>',type:'董事',shares:1000000,ratio:30}
  requests[1].resolve({ok:true,page:'ownership',symbol,ownership:{
    top:[{...holder,shareType:'A类股份'},{...holder,shareType:'B类股份'}],date:'2025-01-20',
    institutions:{date:'2025-09-30',count:12,shares:200000,ratio:15,top:[{...holder,name:'Institution',change:-500}]}
  }})
  await setImmediate()
  assert.match(panel.textContent,/2025-01-20/)
  assert.match(panel.textContent,/不能相加/)
  assert.doesNotMatch(panel.textContent,/60.00%|2025-09-30/)
  assert.equal(find('img'),null)
  find('[data-group=institutions]').click()
  assert.match(panel.textContent,/2025-09-30/)
  assert.match(panel.textContent,/-500/)
  assert.doesNotMatch(panel.textContent,/2025-01-20/)
  assert.equal(requests.length,2)
})

test('cross-market related funds expose weights and support local market, owned and code filters',async t=>{
  const {w,panel,requests,sync,find}=app(t)
  const symbol='09888.HK'
  sync(symbol)
  find('[data-issuer-page=related]').click()
  assert.deepEqual(requests.map(r=>r.action),['foreign_company','foreign_company','etf_peers'])
  const rows=[{symbol:'FUND.US',name:'基金一',weight:134.65},{symbol:'03067.HK',name:'基金二',weight:1.7},
    {symbol:'510001.XSHG',name:'基金三',weight:1.2}]
  requests[1].resolve({ok:true,page:'related',symbol,related:{rows,source:'富途',partial:true,excluded:3}})
  requests[2].resolve({ok:true,items:[{symbol:'510001.XSHG'}]})
  await setImmediate()
  assert.match(panel.textContent,/134.65%/)
  assert.match(panel.textContent,/仅显示部分结果/)
  assert.doesNotMatch(panel.textContent,/持股数|持股市值|报告期末/)
  find('[data-group=held]').click()
  assert.equal(find('[data-related]').dataset.related,'510001.XSHG')
  find('[data-group=all]').click()
  const select=find('select')
  select.value='HK'
  select.dispatchEvent(new w.Event('change'))
  assert.equal(panel.querySelectorAll('[data-related]').length,1)
  assert.equal(find('[data-related]').dataset.related,'03067.HK')
  select.value=''
  select.dispatchEvent(new w.Event('change'))
  find('input').value='fund.us'
  find('input').dispatchEvent(new w.Event('input'))
  assert.equal(find('[data-related]').dataset.related,'FUND.US')
  assert.equal(requests.length,3)
})

const sampleFund={symbol:'A.US',name:'示例 ETF',date:'2025-03-02',quoteDate:'2025-03-05',
  rows:[{name:'One<img>',symbol:'TEST.US',weight:3,change:2,date:'2025-03-05',contribution:.06},
    {name:'Two',symbol:'09888.HK',weight:6.25,change:4,date:'2025-03-04',contribution:null}],
  distributions:{sectors:{date:'2025-01-30',rows:[{name:'Industrials',nameZh:'工业',weight:10}]},
    regions:{date:'2025-02-01',rows:[{name:'China',nameZh:'中国',weight:14}]}}}

test('foreign ETF offers holdings, allocations and exact-code top-ten overlap without portfolio access',async t=>{
  const {w,panel,requests,sync,find}=app(t)
  const symbol='A.US'
  sync(symbol)
  requests[0].resolve({ok:true,page:'overview',symbol,isFund:true,nonEquity:true,fund:sampleFund})
  await setImmediate()
  assert.equal(find('[data-issuer-page]'),null)
  assert.equal(find('[data-stock]').dataset.stock,'09888.HK')
  assert.equal(find('img'),null)
  assert.match(panel.textContent,/工业/)
  assert.match(panel.textContent,/2025-03-04/)
  find('[data-sort=weight]').click()
  assert.equal(find('[data-stock]').dataset.stock,'TEST.US')
  find('[data-allocation-key=regions]').click()
  assert.match(panel.textContent,/2025-02-01/)
  assert.match(panel.textContent,/中国/)
  find('[data-etf-tab=overlap]').click()
  const search=find('input')
  search.value='示例'
  search.dispatchEvent(new w.Event('input'))
  assert.equal(find('form'),null)
  find('[data-search-fund]').click()
  assert.equal(requests[1].action,'foreign_etf_search')
  assert.equal(requests[1].args.query,'示例')
  requests[1].resolve({ok:true,items:[{symbol,name:'当前'},{symbol:'B.US',name:'示例乙'}]})
  await setImmediate()
  assert.equal(panel.querySelectorAll('[data-choice]').length,1)
  find('[data-choice]').click()
  assert.equal(requests[2].args.page,'fund')
  const other={...sampleFund,symbol:'B.US',date:'2025-03-03',rows:[
    {symbol:'09888.HK',weight:4.25},{symbol:'TEST.US',weight:9},{symbol:'BIDU.US',weight:10}]}
  requests[2].resolve({ok:true,page:'fund',symbol:'B.US',fund:other})
  await setImmediate()
  assert.match(panel.textContent,/7.250%/)
  assert.match(panel.textContent,/更新日不同/)
  assert.equal(requests.length,3)
  search.dispatchEvent(new w.KeyboardEvent('keydown',{key:'Enter',cancelable:true}))
  requests[3].resolve({ok:true,items:[{symbol:'C.US',name:'示例丙'}]})
  await setImmediate()
  find('[data-choice]').click()
  requests[4].resolve({ok:true,page:'fund',symbol:'C.US',fund:{...other,symbol:'C.US',rows:[{symbol:'BIDU.US',weight:10}]}})
  await setImmediate()
  assert.match(panel.textContent,/无法确定完整组合/)
  assert.doesNotMatch(find('dl').textContent,/0\.00/)
})

test('stale classification and comparison replies never replace a newer listing',async t=>{
  const {w,requests,sync,find}=app(t)
  const nav=w.document.createElement('button')
  nav.id='securityTabCompany'
  nav.textContent='公司'
  w.document.body.append(nav)
  sync('ETF.US','chart')
  sync('NEW.US','chart')
  requests[0].resolve({ok:true,symbol:'ETF.US',page:'classify',isFund:true})
  await setImmediate()
  assert.equal(nav.textContent,'公司')
  sync('ETF.US')
  requests[2].resolve({ok:true,page:'overview',symbol:'ETF.US',isFund:true,nonEquity:true,fund:{...sampleFund,symbol:'ETF.US'}})
  await setImmediate()
  assert.equal(nav.textContent,'ETF分析')
  find('[data-etf-tab=overlap]').click()
  find('input').value='基金'
  find('[data-search-fund]').click()
  sync('NEW.US')
  requests[3].resolve({ok:true,items:[{symbol:'B.US',name:'示例乙'}]})
  await setImmediate()
  assert.equal(find('[data-choice]'),null)
  assert.ok(find('[data-issuer-page=overview]'))
})

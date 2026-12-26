import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html=['industry_chain','sector'].map(name=>readFileSync(new URL('../portfolio/'+name+'.html',import.meta.url),'utf8')).join('')
const a='600000.XSHG', b='000001.XSHE', c='600001.XSHG'
const overview={ok:true,symbol:a,date:'2026-05-06',industry:'行业<img>',board:'016074',source:'东方财富',
  valuationDate:'2026-05-06',summary:{count:3,up:0,flat:0,down:3,missing:0,change:-5,cap:6e8,rank:2,rankCount:8,peCount:2,pbCount:3},
  rows:[{symbol:a,name:'示例甲',cap:1e8,close:1,change:-3},{symbol:b,name:'示例乙',cap:2e8,change:-6},
    {symbol:c,name:'示例丙',cap:3e8,change:-6}]}
const trend={ok:true,symbol:a,board:overview.board,ranges:{'3m':{minCount:2,maxCount:3,
  points:[{date:'2026-02-06',stock:0,industry:0,benchmark:0},{date:'2026-05-06',stock:-5,industry:2,benchmark:4}]}}}
const peers={...overview,reportDate:'2026-03-31',reportCount:2,yearBaseDate:'2025-05-06',yearDate:'2026-05-06',
  rows:overview.rows.map((row,i)=>({...row,margin:[0,3,null][i],profitYoY:[null,14,0][i]}))}
function fixture(t) {
  const dom=new JSDOM('<head>'+html+'</head><body><section></section></body>',{runScripts:'outside-only',pretendToBeVisual:true})
  const w=dom.window
  t.after(()=>w.close())
  const panel=w.document.querySelector('section'), requests=[], opened=[], origin={}
  Object.assign(w,{
    __FT_KLINE_APP__:{action:(name,args)=>new Promise(resolve=>requests.push({name,args,resolve}))},
    openTickerSymbolChart:async (...args)=>{opened.push(args);sync(a,'chart')},
    workspaceTabForSymbol:()=>origin,
    dismissActivityNotice(){},reportSize(){},reloadIconMarkup:()=>'',
    escapeHtml:s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),
  })
  for(const script of w.document.querySelectorAll('script')) w.eval(script.textContent)
  const sync=(symbol=a,tab='sector',lang='zh')=>w.portfolioSector.sync(panel,symbol,symbol,tab,lang)
  const find=q=>panel.querySelector(q)
  const resolve=async(key,data)=>{
    requests.findLast(r=>r.name==='sector_'+key).resolve(data)
    await setImmediate()
  }
  return {w,panel,requests,opened,origin,sync,find,resolve}
}

test('industry is lazy, restricted to mainland companies and ignores late responses from previous symbols',async t=>{
  const {w,sync,requests,panel,resolve}=fixture(t)
  assert.equal(sync(a,'chart'),false)
  for(const symbol of ['510300.XSHG','159995.XSHE','000300.XSHG','AAPL.XNAS','600000.XSHE','']){
    assert.equal(sync(symbol),false)
  }
  assert.equal(requests.length,0)
  assert.equal(sync(),true)
  sync()
  assert.equal(requests.length,2)
  sync(b)
  for(const r of requests.slice(0,2))r.resolve(overview)
  await setImmediate()
  assert.doesNotMatch(panel.textContent,/示例甲/)
  await resolve('overview',{...overview,symbol:b,board:''})
  await resolve('tags',{ok:false})
  assert.equal(requests.length,4)
  assert.match(panel.textContent,/示例乙/)
  assert.equal(w.portfolioSector.active,true)
  assert.equal(panel.getAttribute('aria-busy'),'false')
  assert.equal(sync(b,'company'),false)
  assert.equal(w.portfolioSector.active,false)
})

test('industry separates daily relative performance from cumulative returns and safely renders theme notes',async t=>{
  const {sync,find,panel,requests,resolve,w}=fixture(t)
  sync()
  await resolve('overview',overview)
  assert.equal(requests.at(-1).name,'sector_trend')
  assert.equal(requests.at(-1).args.board,overview.board)
  assert.match(panel.textContent,/跑赢行业 2.00 个百分点/)
  await resolve('tags',{ok:true,symbol:a,path:['分类A','分类B','分类C'],concepts:[{name:'概念<img>',reason:'解释<img>'}]})
  find('[data-concept]').click()
  assert.match(panel.textContent,/解释<img>/)
  await resolve('trend',trend)
  assert.equal(panel.querySelectorAll('img').length,0)
  assert.equal(panel.querySelectorAll('.s-plot polyline').length,3)
  assert.match(find('.s-legend').textContent,/-5.00%/)
  find('.s-plot').dispatchEvent(new w.KeyboardEvent('keydown',{key:'Home'}))
  assert.match(find('.s-legend').textContent,/2026-02-06/)
  find('[data-period="1y"]').click()
  assert.match(find('.s-chart').textContent,/交易日不足/)
  assert.equal(panel.getAttribute('aria-busy'),'false')
  sync(a,'sector','en')
  assert.match(panel.textContent,/Ahead of industry by 2.00 pp/)
  assert.equal(requests.length,3)
})

test('peers pin the stock, keep missing values last in both directions, search, open a chart and restore selection',async t=>{
  const {sync,find,requests,resolve,w,opened,origin,panel}=fixture(t)
  sync()
  await resolve('overview',overview)
  find('[data-sector-page=peers]').click()
  assert.equal(requests.at(-1).name,'sector_peers')
  await resolve('peers',peers)
  await resolve('trend',trend)
  assert.equal(find('.s-current').dataset.peer,a)
  assert.equal(find('tbody tr').dataset.peer,c)
  assert.match(find('.s-current').textContent,/0.00%/)
  assert.match(panel.textContent,/2026-03-31/)
  assert.match(panel.textContent,/2025-05-06 至 2026-05-06/)
  for(let i=0;i<2;i++){
    find('[data-sort=margin]').click()
    assert.equal(find('tbody tr').dataset.peer,b)
    assert.equal(find('tbody tr:last-child').dataset.peer,c)
  }
  const input=find('.s-filter')
  for (const q of ['000001','示例乙']) {
    input.value=q
    input.dispatchEvent(new w.Event('input'))
    assert.equal(panel.querySelectorAll('tbody tr').length,1)
    assert.equal(find('.s-current').dataset.peer,a)
  }
  find('tbody tr td').click()
  await setImmediate()
  assert.deepEqual(opened,[[b,'示例乙']])
  assert.equal(origin.securityTab,'sector')
  sync()
  await resolve('peers',peers)
  assert.equal(find('.s-filter').value,'示例乙')
  assert.equal(find('th[aria-sort=ascending] button').dataset.sort,'margin')
})

test('a failed refresh keeps the last dated result without mixing a wrong symbol or hanging',async t=>{
  const {sync,find,resolve,panel,requests,w}=fixture(t)
  sync()
  await resolve('overview',overview)
  await resolve('tags',{ok:false})
  await resolve('trend',trend)
  const refresh=w.portfolioSector.refresh()
  assert.equal(requests.at(-1).args.refresh,true)
  await resolve('overview',{...overview,symbol:b})
  await resolve('tags',{ok:false})
  await resolve('trend',{ok:false})
  await refresh
  assert.match(panel.textContent,/更新失败/)
  assert.match(panel.textContent,/沿用缓存/)
  assert.match(panel.textContent,/示例甲/)
  assert.equal(find('[data-s-refresh]').disabled,false)
  assert.equal(find('.s-plot polyline')!==null,true)
})

const alias={name:'A',anonymous:true,amount:5e7,share:12}
const chain={
  ok:true,symbol:a,name:'示例甲',offerings:['材料<img>'],productDate:'2026-06-30',
  parties:{ok:true,date:'2025-12-31',url:'https://example.org',
    suppliers:{rows:[alias],complete:true,share:12,amount:5e7},
    customers:{rows:[{...alias,share:29,amount:1.2e8}],complete:true,share:29,amount:1.2e8}},
  products:{date:'2026-06-30',up:[{name:'原料',evidence:'采购原料<img>'}],down:[{name:'应用',evidence:'用于应用'}]},
}
async function showChain(t,result=chain) {
  const ctx=fixture(t)
  ctx.sync()
  ctx.find('[data-sector-page=chain]').click()
  await ctx.resolve('chain',result)
  return ctx
}

test('company disclosures keep identical aliases independent, with distinct totals, details and no links',async t=>{
  const {panel,find,w,requests}=await showChain(t)
  assert.equal(panel.getAttribute('aria-busy'),'false')
  assert.equal(requests.at(-1).name,'sector_chain')
  assert.equal(panel.querySelectorAll('.ic-node').length,3)
  assert.equal(panel.querySelectorAll('[data-branch],img').length,0)
  assert.match(find('.ic-info').textContent,/其余 88.00%/)
  assert.match(find('.ic-info').textContent,/其余 71.00%/)
  find('.ic-up button').click()
  assert.match(find('.ic-info').textContent,/供应商（匿名）.*\s*采购金额 5000.00 万 · 占采购 12.00%/)
  assert.equal(find('[data-chart]'),null)
  find('.ic-down button').click()
  assert.match(find('.ic-info').textContent,/销售金额 1.20 亿 · 占销售 29.00%/)
  assert.equal(find('[data-center]'),null)
  find('[data-disclosure]').click()
  assert.equal(panel.querySelectorAll('.ic-pair table').length,2)
  const input=find('[data-find]')
  input.value='A'
  input.dispatchEvent(new w.Event('input'))
  assert.equal(panel.querySelectorAll('[data-jump]').length,2)
  assert.match(find('[data-jump]').textContent,/供应商/)
  assert.match(find('[data-jump="2"]').textContent,/客户/)
  find('[data-jump]').click()
  assert.match(find('.ic-info').textContent,/供应商/)
  find('[data-full]').click()
  assert.ok(w.document.querySelector('.ic-full'))
  w.document.dispatchEvent(new w.KeyboardEvent('keydown',{key:'Escape'}))
  assert.ok(find('.chain-view:not(.ic-full)'))
  const before=find('.ic-scene').style.transform
  find('[data-zoom=in]').click()
  assert.notEqual(find('.ic-scene').style.transform,before)
  find('[data-fit]').click()
  assert.equal(find('.ic-scene').style.transform,before)
})

test('product evidence and candidate A shares have no counterparty edges and survive chart navigation',async t=>{
  const {panel,find,requests,opened,sync,resolve}=await showChain(t)
  find('[data-mode=products]').click()
  assert.match(find('.ic-title').textContent,/2026-06-30/)
  assert.equal(find('[data-disclosure]').hidden,true)
  assert.equal(find('[data-branch]'),null)
  find('.ic-down button').click()
  assert.equal(find('[data-related]'),null)
  find('.ic-up button').click()
  assert.equal(find('.ic-quote').textContent,'采购原料<img>')
  assert.equal(find('img'),null)
  assert.equal(requests.at(-1).name,'sector_chain')
  find('[data-related]').click()
  assert.equal(requests.at(-1).args.product,'原料')
  await resolve('products',{ok:false,symbol:a,product:'原料',reason:'unavailable'})
  assert.match(find('.ic-info').textContent,/暂时不可用/)
  assert.doesNotMatch(find('.ic-info').textContent,/暂无可核对/)
  find('[data-related]').click()
  const match={symbol:c,name:'示例丙',product:'原料'}
  await resolve('products',{ok:true,symbol:a,product:'原料',matches:[match]})
  assert.match(find('.ic-info').textContent,/未证实/)
  assert.equal(panel.querySelectorAll('.ic-node').length,3)
  find('[data-candidate]').click()
  await setImmediate()
  assert.deepEqual(opened,[[c,match.name]])
  sync()
  assert.equal(find('[data-mode=products]').getAttribute('aria-pressed'),'true')
  assert.match(find('[data-candidate]').textContent,/示例丙/)
  assert.equal(requests.filter(r=>r.name==='sector_chain').length,1)
})

test('verified listings expand on the same side, preserve each reporting issuer and stop cycles',async t=>{
  const linked=(symbol,name,listing,date)=>({...chain,symbol,name,parties:{ok:true,date,historical:symbol===b,
    suppliers:{complete:false,rows:[{...alias,anonymous:false,name:listing.name,listing}]}}})
  const second={symbol:b,name:'示例乙'}
  const {panel,find,resolve,requests}=await showChain(t,linked(a,chain.name,second,'2025-12-31'))
  assert.match(find('.ic-info').textContent,/合计未核实/)
  assert.doesNotMatch(find('.ic-info').textContent,/其余/)
  find('[data-branch]').click()
  assert.equal(requests.at(-1).args.symbol,b)
  await resolve('chain',linked(b,second.name,chain,'2024-12-31'))
  assert.equal(panel.querySelectorAll('.ic-node').length,3)
  assert.equal(panel.querySelectorAll('[data-branch]').length,1)
  find('[data-item="2"]').click()
  assert.match(find('.ic-info').textContent,/示例乙 · 供应商/)
  assert.match(find('.ic-info').textContent,/2024-12-31/)
  assert.match(find('.ic-info').textContent,/历史披露/)
  assert.match(find('[data-item="2"]').textContent,/历史 2024-12-31/)
  assert.equal(find('[data-chart]'),null)
  find('[data-branch]').click()
  assert.equal(panel.querySelectorAll('.ic-node').length,2)
  find('[data-center]').click()
  await setImmediate()
  assert.match(find('.ic-title').textContent,/示例乙/)
  find('[data-reset]').click()
  assert.match(find('.ic-title').textContent,/示例甲/)
})

test('empty or wrong disclosures never create links, stale responses do not replace another stock',async t=>{
  const {panel,find,w,resolve,sync}=await showChain(t,{...chain,parties:{ok:false,reason:'empty'},products:{}})
  assert.equal(find('.ic-node'),null)
  assert.match(find('.ic-explain').textContent,/暂无/)
  const refresh=w.portfolioSector.refresh()
  await resolve('chain',{...chain,symbol:b})
  await refresh
  assert.match(find('.ic-warnings').textContent,/缓存/)
  assert.equal(find('.ic-node'),null)
  w.portfolioSector.refresh()
  sync(c)
  await resolve('chain',chain)
  assert.equal(find('.chain-view'),null)
  assert.doesNotMatch(panel.textContent,/示例甲/)
})

test('material-only results open the supported view and keep unavailable counterparties blank',async t=>{
  const {find}=await showChain(t,{...chain,parties:{ok:false,reason:'unavailable'}})
  assert.equal(find('[data-mode=products]').getAttribute('aria-pressed'),'true')
  find('[data-mode=parties]').click()
  assert.equal(find('.ic-canvas').hidden,true)
  assert.match(find('.ic-explain').textContent,/未能核对/)
})

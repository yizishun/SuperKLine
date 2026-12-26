import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const html=readFileSync(new URL('../portfolio/sector.html',import.meta.url),'utf8')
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
  w.eval(w.document.querySelector('script').textContent)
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

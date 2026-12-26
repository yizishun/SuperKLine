import {test} from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {setImmediate} from 'node:timers/promises'
import {JSDOM} from 'jsdom'

const html=['sector','foreign_sector'].map(name=>readFileSync(new URL('../portfolio/'+name+'.html',import.meta.url),'utf8')).join('')
function fixture(t){
  const dom=new JSDOM('<head>'+html+'</head><body><section></section></body>',{runScripts:'outside-only'})
  const w=dom.window, panel=w.document.querySelector('section'), requests=[], opened=[], origin={}
  t.after(()=>w.close())
  Object.assign(w,{
    __FT_KLINE_APP__:{action:(name,args)=>new Promise(resolve=>requests.push({name,args,resolve}))},
    portfolioForeign:symbol=>/\.(HK|US)$/.test(symbol),
    openTickerSymbolChart:async (...args)=>{opened.push(args);sync(args[0],'chart')},
    workspaceTabForSymbol:()=>origin, dismissActivityNotice(){},reportSize(){},reloadIconMarkup:()=>'',
    escapeHtml:s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;')
  })
  for(const script of w.document.querySelectorAll('script')) w.eval(script.textContent)
  const sync=(symbol,tab='sector',lang='zh')=>w.portfolioSector.sync(panel,symbol,symbol,tab,lang)
  const find=q=>panel.querySelector(q)
  const reply=async(index,value)=>{
    const {args,resolve}=requests[index]
    resolve({ok:true,symbol:args.symbol,page:args.page,board:'US.LIST2004',market:'US',currency:'USD',
      date:'2026-05-05',time:'16:00:00',industry:'行业<img>',...value})
    await setImmediate()
  }
  return {w,panel,requests,opened,origin,sync,find,reply}
}
const overview={summary:{rank:1,rankCount:4,change:1,count:3,up:2,flat:0,down:1,cap:4e9,amount:10,pe:18,pb:2},
  stock:{symbol:'DEMO.US',name:'样本',change:2,date:'2026-05-05'},concepts:['<img>','2','3','4','5','6','7']}
const points=[{date:'2026-02-05',stock:0,industry:0,benchmark:0},{date:'2026-05-05',stock:2,industry:1,benchmark:-4}]
const trend={benchmark:'标普500指数',ranges:{'3m':{points},'1m':{points,partial:true},'1y':{points:[]}}}
const peers={reportDate:'2025-12-31',reportCount:2,reportLimit:240,rows:[
  {name:'样本',symbol:'DEMO.US',currency:'USD',cap:8e8,pe:-2},
  {name:'甲股<img>',symbol:'BRK.B.US',currency:'USD',cap:10e8,pe:10,reportDate:'2025-12-31',revenueYoY:3},
  {name:'公司',symbol:'Z.US',currency:'USD',cap:12e8,pe:9},
].map(r=>({...r,date:'2026-05-05'}))}

test('foreign industry handles only the active HK/US view and releases the mainland view intact',async t=>{
  const {w,sync,requests,reply,panel,find}=fixture(t)
  assert.equal(sync('DEMO.US','chart'),false)
  assert.equal(sync('100.HSI'),false)
  assert.equal(requests.length,0)
  sync('09888.HK')
  sync('DEMO.US')
  assert.ok(requests.every(r=>r.name==='foreign_sector'))
  await reply(0,{...overview,industry:'旧行业'})
  assert.doesNotMatch(panel.textContent,/旧行业/)
  await reply(1,overview)
  assert.equal(requests[2].args.board,'US.LIST2004')
  assert.equal(requests[2].args.page,'trend')
  assert.equal(find('img'),null)
  assert.match(panel.textContent,/跑赢行业/)
  assert.doesNotMatch(panel.textContent,/沪深|等权|产业链/)
  assert.equal(panel.querySelectorAll('[data-sector-page]').length,2)
  assert.equal(w.portfolioSector.active,true)
  sync('600000.XSHG')
  await reply(2,trend)
  assert.equal(find('.foreign-sector'),null)
  assert.deepEqual(requests.slice(-2).map(r=>r.name),['sector_tags','sector_overview'])
})

test('trend supports range changes and keyboard, and requires no synthetic benchmark',async t=>{
  const {w,sync,reply,panel,find}=fixture(t)
  sync('DEMO.US')
  await reply(0,overview)
  await reply(1,trend)
  assert.equal(panel.querySelectorAll('polyline').length,3)
  assert.match(find('.s-legend').textContent,/标普500指数.*-4.00%/)
  find('.s-plot').dispatchEvent(new w.KeyboardEvent('keydown',{key:'Home'}))
  assert.match(find('.s-legend time').textContent,/2026-02-05/)
  find('[data-period="1y"]').click()
  assert.match(panel.textContent,/共同交易日不足/)
  find('[data-period="1m"]').click()
  assert.match(panel.textContent,/不足一个月/)
  find('[data-concepts]').click()
  assert.equal(find('[data-concepts]').getAttribute('aria-expanded'),'true')
  find('[data-s-refresh]').click()
  await reply(2,overview)
  await reply(3,{...trend,benchmark:''})
  assert.equal(panel.querySelectorAll('polyline').length,2)
  assert.match(panel.textContent,/大盘数据不完整/)
})

test('peer filter, sticky anchor, sorting, exchange class ticker, stale refresh and return navigation',async t=>{
  const {w,sync,requests,reply,panel,find,opened,origin}=fixture(t)
  sync('DEMO.US')
  find('[data-sector-page=peers]').click()
  await reply(1,peers)
  await reply(0,overview)
  assert.equal(requests.length,2)
  assert.equal(find('img'),null)
  assert.equal(find('.s-current').dataset.peer,'DEMO.US')
  assert.match(find('.s-current').textContent,/亏损/)
  assert.equal(find('tbody tr').dataset.peer,'Z.US')
  find('[data-sort=pe]').click()
  assert.equal(find('tbody tr').dataset.peer,'BRK.B.US')
  assert.equal(find('tbody .s-code').textContent,'BRK.B')
  find('.s-filter').value='brk.b'
  find('.s-filter').dispatchEvent(new w.Event('input'))
  assert.equal(panel.querySelectorAll('tbody tr').length,1)
  assert.equal(find('.s-current').dataset.peer,'DEMO.US')
  find('[data-s-refresh]').click()
  assert.equal(requests[2].args.refresh,true)
  await reply(2,{ok:false,error:'rate'})
  assert.match(panel.textContent,/稍后刷新.*上次成功/)
  find('tbody tr').click()
  await setImmediate()
  assert.equal(opened[0][0],'BRK.B.US')
  assert.equal(origin.securityTab,'sector')
  sync('DEMO.US')
  assert.equal(requests[3].args.page,'peers')
  await reply(3,peers)
  assert.equal(find('.s-filter').value,'brk.b')
})

test('peer search ignores exchange suffixes for partial matches but accepts a full listing code',async t=>{
  const {w,sync,reply,panel,find}=fixture(t)
  sync('DEMO.US')
  find('[data-sector-page=peers]').click()
  await reply(1,{...peers,rows:[...peers.rows,{name:'示例',symbol:'S.US',currency:'USD',close:0.0002,date:'2026-05-05'}]})
  for(const keyword of ['s','S.US','s.us']) {
    find('.s-filter').value=keyword
    find('.s-filter').dispatchEvent(new w.Event('input'))
    assert.equal(panel.querySelectorAll('tbody [data-peer]').length,1)
    assert.equal(find('tbody tr').dataset.peer,'S.US')
    assert.match(find('tbody tr').textContent,/0\.0002/)
  }
})

test('unavailable classification and login are distinct, and another listing cannot replace this one',async t=>{
  const {sync,requests,reply,panel,find}=fixture(t)
  sync('03067.HK')
  await reply(0,{ok:false,error:'unclassified'})
  assert.match(panel.textContent,/暂无富途行业分类/)
  assert.equal(requests.length,1)
  find('[data-s-refresh]').click()
  await reply(1,{ok:false,error:'login'})
  assert.match(panel.textContent,/连接行情/)
  sync('DEMO.US')
  await reply(2,{...overview,symbol:'WRONG.US'})
  assert.match(panel.textContent,/暂时无法读取/)
  assert.equal(find('.s-plot'),null)
})

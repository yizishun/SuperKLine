import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const source = readFileSync(new URL('../portfolio/market.html',import.meta.url),'utf8')
const first = '600000.XSHG'
const second = '000001.XSHE'
const weights = {ok:true,as_of:'2025-01-03',quoteTime:null,stocks:[
  {symbol:first,direct:10,weight:15},{symbol:second,direct:0,weight:12},
]}
const day = {ok:true, period:'day',date:'2025-01-06',baseDate:'2025-01-03',source:'测试',breadth:{up:2,flat:0,down:1},
  industries:[{name:'示例<img>',cap:900,change:2,up:2,down:0},{name:'行业乙',cap:100,change:-1,up:0,down:1}],
  stocks:[{symbol:first,name:'股票甲',cap:500,industry:'示例<img>',change:1},
    {symbol:second,name:'股票乙',cap:400,industry:'示例<img>',change:3},
    {symbol:'600001.XSHG',name:'股票丙',cap:100,industry:'行业乙',change:-1}]}
function app(t) {
  const dom = new JSDOM('<head>'+source+'</head><body><section></section></body>',{runScripts:'outside-only',pretendToBeVisual:true})
  const w = dom.window
  t.after(()=>w.close())
  const panel=w.document.querySelector('section'), requests=[],opened=[]
  const find=q=>panel.querySelector(q)
  w.HTMLElement.prototype.scrollIntoView=()=>{}
  Object.defineProperties(w.HTMLElement.prototype,{clientWidth:{get:()=>900},clientHeight:{get:()=>500}})
  Object.assign(w,{
    __FT_KLINE_APP__:{action:(name,args)=>new Promise(resolve=>requests.push({name,args,resolve}))},
    openTickerSymbolChart:async (symbol,name)=>opened.push([symbol,name]),
    reloadIconMarkup:()=>'',reportSize(){},
    escapeHtml:s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),
  })
  w.eval(w.document.querySelector('script').textContent)
  const sync=tab=>w.portfolioMarket.sync(panel,tab,'zh')
  sync('chart')
  assert.equal(requests.length,0)
  sync('market')
  const resolve=(key,data)=>requests.findLast(r=>r.name==='market_'+key).resolve(data)
  return {find,resolve,sync,requests,opened,panel}
}

test('local market keeps the full market denominator and distinguishes direct and look-through holdings',async t=>{
  const {find,resolve,requests,panel,opened}=app(t)
  assert.equal(requests.length,4)
  assert.doesNotMatch(panel.textContent,/主力资金|Capital flows/)
  resolve('map',day)
  resolve('weights',weights)
  resolve('breadth',{ok:true,date:day.date,limitUp:1,limitDown:0,amount:10e8,previousAmount:8e8,amountTime:'11:20'})
  await setImmediate()
  assert.match(find('.m-breadth').textContent,/66.67%/)
  assert.match(find('.m-breadth').textContent,/\+25.00%/)
  assert.equal(find('.m-map img'),null)
  assert.equal(panel.querySelectorAll('.m-map rect').length,2)
  assert.match(find('.m-ranks tbody').textContent,/27.00%/)
  find('[data-m-scope=direct]').click()
  assert.equal(panel.querySelectorAll('.m-ranks tbody tr').length,1)
  assert.match(find('.m-ranks tbody').textContent,/10.00%/)
  assert.match(find('.m-ranks tbody').textContent,/\+1.00%/)
  assert.equal(find('.m-ranks tbody tr').cells[2].textContent,'1')
  find('[data-m-scope=through]').click()
  assert.match(find('.m-ranks tbody').textContent,/\+2.00%/)
  find('button[data-m-focus]').click()
  assert.equal(panel.querySelectorAll('.m-map rect').length,2)
  assert.match(find('.m-ranks tbody').textContent,/15.00%/)
  assert.match(find('.m-ranks tbody').textContent,/12.00%/)
  find('[data-m-sort=weight]').click()
  assert.match(find('.m-ranks tbody tr').textContent,/股票甲/)
  find('[data-m-sort=weight]').click()
  assert.match(find('.m-ranks tbody tr').textContent,/股票乙/)
  find('.m-map rect').dispatchEvent(new panel.ownerDocument.defaultView.MouseEvent('click',{bubbles:true}))
  assert.deepEqual(opened,[[first,'股票甲']])
  assert.equal(requests.length,4)
})

test('late periods do not overwrite the selected period, and failed refreshes retain labeled data',async t=>{
  const {find,resolve,requests,sync}=app(t)
  resolve('map',day)
  resolve('weights',weights)
  resolve('indices',{ok:false})
  resolve('breadth',{ok:true,date:'2025-01-07',up:null,limitUp:4})
  await setImmediate()
  assert.doesNotMatch(find('.m-breadth').textContent,/66.67%/)
  assert.match(find('.m-indices').textContent,/加载失败/)
  find('[data-m-period="5d"]').click()
  find('[data-m-period="1m"]').click()
  resolve('map',{...day,period:'1m',baseDate:'2024-12-06'})
  requests.find(r=>r.args.period==='5d').resolve({...day,period:'5d',baseDate:'2024-12-27'})
  await setImmediate()
  assert.match(find('.m-industries').textContent,/2024-12-06/)
  assert.doesNotMatch(find('.m-industries').textContent,/2024-12-27/)
  find('[data-m-refresh]').click()
  assert.equal(requests.at(-1).args.refresh,true)
  resolve('map',{ok:false})
  await setImmediate()
  assert.match(find('.m-industries').textContent,/保留上次数据/)
  assert.match(find('.m-industries').textContent,/2024-12-06/)
  sync('sector')
  const original=find('.m-indices').textContent
  resolve('indices',{ok:true,items:[]})
  await setImmediate()
  assert.equal(find('.m-indices').textContent,original)
})

test('index details show the selected path, handle missing intraday data and support arrow keys',async t=>{
  const {find,resolve}=app(t)
  const ranges={'1d':{points:[],labels:[],pct:0},'5d':{points:[100,110],labels:['A','B'],base:100,pct:10}}
  resolve('indices',{ok:true,items:[{name:'示例',symbol:'000300.XSHG',close:110,as_of:'2025-01-06',ranges}]})
  await setImmediate()
  assert.equal(find('.m-index svg'),null)
  find('[data-m-range="5d"]').click()
  find('.m-index').click()
  const svg=find('.m-detail svg')
  assert.match(find('[data-level]').textContent,/B.*110.00.*10.00%/)
  svg.dispatchEvent(new svg.ownerDocument.defaultView.KeyboardEvent('keydown',{key:'ArrowLeft'}))
  assert.match(find('[data-level]').textContent,/A.*100.00/)
  find('[data-m-range="1d"]').click()
  assert.equal(find('.m-detail svg'),null)
})

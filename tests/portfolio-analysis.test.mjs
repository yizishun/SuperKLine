import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const read = file => readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
const html = read('panel.html').replace('<!-- portfolio-analysis -->',()=>read('analysis.html'))
const stock = {name:'示例股票',symbol:'600000.XSHG',qty:100,cost:'9',price:10,value:1000,pnl:100,weight:50,dayPnl:20,change:2}
const fund = {...stock,name:'示例ETF',symbol:'510300.XSHG',qty:200,price:5,dayPnl:-10}
const account = {id:'demo',enabled:true,name:'测试',items:[stock,fund],as_of:'2025-01-10'}
const snapshot = {items:account.items,as_of:account.as_of,quoteTime:'2025-01-13 15:00:00',quoteFrom:'2025-01-13 14:59:52',
  total:2000,pnl:200,dayPnl:10,change:.5}
const breakdown = {total:2000,coverage:60,industryCoverage:60,industryDate:'2025-01-10',
  direct:1000,indirect:200,uncovered:800,
  stocks:[{...stock,name:'示例<img>',industry:'银行',direct:1000,indirect:200,weight:60,value:1200,sources:[{...fund,weight:20,value:200}]}],
  funds:[{...fund,date:'2024-12-31',source:'测试来源',coverage:20,uncovered:800,count:1,status:'partial'}],
  industries:[{name:'银行',weight:50,value:1000},{name:'示例',weight:10,value:200}]}

async function app(t,accounts=[account]){
  const dom = new JSDOM(html,{url:'https://example.invalid/'+'a'.repeat(32)+'/',pretendToBeVisual:true,runScripts:'outside-only'})
  const w=dom.window
  t.after(()=>w.close())
  w.matchMedia=()=>({matches:false})
  const requests=[]
  const response=data=>({ok:true,json:async()=>data})
  w.fetch=async(url,opts)=>{
    if(url.endsWith('/sources'))return response({auto:'自动'})
    if(url.endsWith('/event-badges'))return response({ok:true,unread:0,pending:0})
    if(url.endsWith('/accounts'))return response(accounts)
    if(url.includes('/initial?'))return {ok:false,status:502,json:async()=>({error:'无图表'})}
    return new Promise(done=>requests.push({url,opts,resolve:data=>done(response(data))}))
  }
  const find=selector=>w.document.querySelector(selector)
  w.eval([...w.document.scripts].map(el=>el.textContent).join('\n'))
  await setImmediate()
  assert.equal(requests.length,0)
  find('#analysisToggle').click()
  await setImmediate()
  return {find,requests,byPart:part=>requests.find(r=>r.url.includes('analysis/'+part))}
}

test('analysis works independently of chart and loads look-through only on demand',async t=>{
  const {find,requests,byPart}=await app(t)
  assert.equal(requests.length,2)
  byPart('performance').resolve({mode:'simulated',reason:'仅作模拟',source:'测试',
    points:[{date:'2025-01-09',portfolio:0,benchmark:0},{date:'2025-01-10',portfolio:1,benchmark:2}]})
  byPart('overview').resolve(snapshot)
  await setImmediate()
  assert.match(find('#overviewMetrics').textContent,/2,000.00/)
  assert.match(find('#performance').textContent,/固定持仓模拟/)
  assert.match(find('#quoteStamp').textContent,/14:59:52/)
  find('[data-sort=dayPnl]').click()
  find('[data-sort=dayPnl]').click()
  assert.equal(find('[data-open]')!==null,true)
  assert.match(find('#holdingsTable tbody').firstChild.textContent,/示例ETF/)
  find('[data-tab=exposure]').click()
  const exposure=byPart('exposure')
  assert.deepEqual(JSON.parse(exposure.opts.body),{prices:{'600000.XSHG':10,'510300.XSHG':5}})
  exposure.resolve(breakdown)
  await setImmediate()
  assert.match(find('#exposureMetrics').textContent,/60.00%/)
  assert.equal(find('#throughTable img'),null)
  assert.equal([...find('.industry').childNodes].every(n=>n.nodeType===1),true)
  find('[data-breakdown]').click()
  assert.match(find('.sources').textContent,/直接持有/)
  assert.match(find('.sources').textContent,/示例ETF/)
  assert.match(find('.sources').textContent,/200.00/)
  const search=find('#companySearch')
  search.value='未知'
  search.oninput()
  assert.equal(find('[data-breakdown]'),null)
  search.value='银行'
  search.oninput()
  assert.ok(find('[data-breakdown]'))
  find('#analysisClose').click()
  assert.equal(find('#analysis').hidden,true)
})

test('late account responses never replace a new selection, snapshots are labelled',async t=>{
  const second={...account,id:'next',name:'其他'}
  const {requests,find,byPart}=await app(t,[account,second])
  const old=byPart('overview')
  find('#broker').value='next'
  find('#broker').onchange({target:find('#broker')})
  assert.equal(old.opts.signal.aborted,true)
  requests.find(r=>r.url.includes('overview?broker=next')).resolve({...snapshot,total:3000,quoteTime:null,dayPnl:null,change:null})
  await setImmediate()
  old.resolve(snapshot)
  await setImmediate()
  assert.match(find('#overviewMetrics').textContent,/3,000.00/)
  assert.match(find('#analysisStatus').textContent,/账单快照/)
  find('[data-tab=exposure]').click()
  assert.deepEqual(JSON.parse(byPart('exposure').opts.body),{prices:null})
})

test('an empty account sends no securities to providers',async t=>{
  const {find,requests}=await app(t,[{...account,items:[],as_of:null}])
  assert.match(find('#analysisStatus').textContent,/导入/)
  find('[data-tab=exposure]').click()
  assert.equal(requests.length,0)
})

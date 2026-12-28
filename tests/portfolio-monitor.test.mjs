import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const read=file=>readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
const page=read('research_center.html')
  .replace('<!-- monitor -->',()=>read('monitor.html'))
  .replace('<!-- paper-learning -->',()=>read('paper_learning.html'))
  .replace('<!-- paper-compare -->',()=>read('paper_compare.html'))
  .replace('<!-- research-hub -->',()=>read('research_hub.html'))
  .replace('<!-- research-watch -->',()=>read('research_watch.html'))
  .replace('<!-- research-schedule -->',()=>read('research_schedule.html'))
  .replace('<!-- paper-trading -->',()=>read('paper_trading.html'))
  .replace('<!-- message-center -->',()=>read('message_center.html'))
const now=Date.UTC(2026,1,2,2,30)/1000
const settings={enabled:false,rise:5,fall:5,move:2,cooldown:30}
const allMarkets={CN:true,HK:true,US:true}
const item={market:'CN',symbol:'000001.XSHE',name:'示例 <img>',id:1,active:true,change:6.2,
  rule:'rise',price:10.62,base:10,stamp:now-5,expires:now+1795,source:'公开行情',priority:true}
const market={market:'CN',day:'2026-02-02',status:'扫描中',open:true,total:1000,checked:80,valid:76,failed:3,stale:1,
  priority:1,priorityValid:1,round:2,source:'公开目录',note:'股票 <script>',last:now,next:now+30,lag:75}
const initial={now,revision:1,settings,markets:[market],priority:[{...item,kind:'holding'}],testDue:0,test:null,
  signals:[item,{...item,symbol:'SAMPLE.US',name:'示例美股',id:2,market:'US',active:false,stamp:now-3600,expires:now-1800}],
  activeCount:1,totalCount:2,error:''}

function app(t){
  const dom=new JSDOM('<button id="researchToggle"></button><button id="analysisToggle"></button><button id="eventsToggle"></button>'+page,
    {pretendToBeVisual:true,runScripts:'outside-only'})
  const w=dom.window
  t.after(()=>w.close())
  const find=selector=>w.document.querySelector(selector)
  const actions=[],requests=[],jobs=new Map()
  let serial=0
  w.setTimeout=(fn,ms)=>{jobs.set(++serial,{fn,ms});return serial}
  w.clearTimeout=id=>jobs.delete(id)
  const tick=ms=>{
    const [id,{fn}]=[...jobs].find(([,job])=>job.ms===ms)
    jobs.delete(id)
    fn()
  }
  Object.assign(w,{
    $:find,el:(tag,text)=>Object.assign(w.document.createElement(tag),{textContent:text}),
    pauseBook:()=>actions.push('pause'),loadBook:()=>actions.push('resume'),
    portfolioEventCenter:{close:()=>actions.push('events')},portfolioAnalysis:{close:()=>actions.push('analysis')},
    openMonitorChart:row=>actions.push(row.id),dialog:{open:false},list:{matches:()=>false},
    api:(path,body,signal)=>path==='research'?new Promise(()=>{}):new Promise((resolve,reject)=>requests.push({
      path,body:JSON.parse(body),signal,reply:(changes={})=>resolve({...initial,...changes}),reject,
    })),
  })
  w.eval([...w.document.scripts].map(script=>script.textContent).join('\n'))
  assert.equal(requests.length,0)
  find('#researchToggle').click()
  find('#researchMonitorTab').click()
  return {find,w,actions,requests,tick,jobs}
}

test('coverage separates pending, stale and missing quotes, shows local time and priority observations safely',async t=>{
  const {find,requests,actions}=app(t)
  assert.equal(requests[0].path,'monitor')
  assert.equal(requests[0].body,null)
  assert.deepEqual(actions,['analysis','events','pause'])
  requests[0].reply()
  await setImmediate()
  assert.match(find('#monitorMarkets tbody').textContent,/80 \/ 1000.*待查 920.*76.*缺报 3.*过期 1.*最大延时 75 秒.*02-02 10:30:00/)
  assert.match(find('#monitorMarkets td').textContent,/2026-02-02/)
  assert.equal(find('#monitorMarkets tbody script'),null)
  assert.match(find('#monitorCount').textContent,/1 只/)
  find('#monitorDetails').open=true
  find('#monitorDetails').ontoggle()
  assert.match(find('#monitorPriority').textContent,/示例 <img>.*持仓.*10:29:55/)
  assert.equal(find('#monitor img'),null)
  assert.equal(find('#monitorEnabled').checked,false)
  assert.equal(find('#monitorSave').disabled,true)
})

test('market, symbol and expiry filters are local and only actual signals offer chart navigation',async t=>{
  const {find,requests,actions}=app(t)
  requests[0].reply({totalCount:350,test:{...item,id:8}})
  await setImmediate()
  assert.match(find('#monitorTestState').textContent,/已生成.*6.20%/)
  assert.match(find('#monitorLimit').textContent,/350 条.*最近 2 条/)
  assert.equal(find('#monitorSignals tbody').rows.length,1)
  assert.match(find('#monitorSignals tbody').textContent,/示例 <img>.*重点.*\+6.20%.*较昨收上涨.*10.62.*参考 10/)
  const filter=find('#monitorFilter')
  filter.value='US'
  filter.onchange()
  assert.match(find('#monitorStatus').textContent,/没有匹配/)
  find('#monitorExpired').click()
  const search=find('#monitorSearch')
  search.value='sample.us'
  search.oninput()
  assert.match(find('#monitorSignals tbody').textContent,/示例美股.*已过期/)
  find('#monitorSignals td:last-child button').click()
  assert.equal(actions.at(-1),2)
  assert.equal(requests.length,1)
})

test('explicit save validates settings, preserves drafts across polls and rejects stale replies',async t=>{
  const {find,requests,tick}=app(t)
  requests[0].reply()
  await setImmediate()
  const save=find('#monitorSave'), rise=find('#monitorRise'), cooldown=find('#monitorCooldown')
  find('#monitorEnabled').click()
  for(const [field,bad] of [[rise,['','0','-1','1.23','101']],[cooldown,['0','0.5','241']]]){
    const old=field.value
    for(const value of bad){
      field.value=value
      field.oninput()
      save.click()
      assert.match(find('#monitorNotice').textContent,/须为/)
      assert.equal(requests.length,1)
    }
    field.value=old
  }
  rise.value='3.2'
  rise.oninput()
  tick(30000)
  requests[1].reply()
  await setImmediate()
  assert.equal(find('#monitorEnabled').checked,true)
  assert.equal(rise.value,'3.2')
  tick(30000)
  save.click()
  save.click()
  assert.equal(requests[2].signal.aborted,true)
  const updated={...settings,rise:3.2,enabled:true,markets:allMarkets}
  assert.deepEqual(requests[3].body,{op:'settings',revision:1,settings:updated})
  requests[3].reply({revision:2,settings:updated})
  await setImmediate()
  requests[2].reply()
  await setImmediate()
  assert.match(find('#monitorNotice').textContent,/已保存/)
  assert.equal(save.disabled,true)
  assert.equal(rise.value,'3.2')
  assert.equal(rise.disabled,false)
})

test('market switches preserve legacy defaults, unsaved choices and closed market history',async t=>{
  const {find,requests,tick}=app(t)
  const active={...settings,enabled:true}
  requests[0].reply({settings:active})
  await setImmediate()
  for(const key of Object.keys(allMarkets))assert.equal(find('#monitor'+key).checked,true)
  assert.equal(find('#monitorSave').disabled,true)
  find('#monitorHK').click()
  find('#monitorUS').click()
  assert.equal(requests.length,1)
  assert.match(find('#monitorNotice').textContent,/尚未保存/)
  tick(10000)
  requests[1].reply({settings:active})
  await setImmediate()
  assert.equal(find('#monitorHK').checked,false)
  assert.equal(find('#monitorUS').checked,false)
  const updated={...active,markets:{CN:true,HK:false,US:false}}
  find('#monitorSave').click()
  assert.deepEqual(requests[2].body,{op:'settings',revision:1,settings:updated})
  assert.equal(find('#monitorHK').disabled,true)
  requests[2].reply({revision:2,settings:updated,markets:[market,{...market,market:'HK',enabled:false}]})
  await setImmediate()
  assert.equal(find('#monitorSave').disabled,true)
  assert.equal(find('#monitorHK').disabled,false)
  assert.match(find('#monitorNotice').textContent,/已保存/)
  assert.match(find('#monitorMarkets tbody tr:first-child').textContent,/扫描中.*下次/)
  const closed=find('#monitorMarkets tbody tr:last-child').textContent
  assert.match(closed,/港股.*已关闭.*80 \/ 1000.*上次进度/)
  assert.doesNotMatch(closed,/下次|待查/)
  find('#monitorCN').click()
  find('#monitorSave').click()
  const allOff={...active,markets:{CN:false,HK:false,US:false}}
  assert.deepEqual(requests[3].body,{op:'settings',revision:2,settings:allOff})
  requests[3].reply({revision:3,settings:allOff})
  await setImmediate()
  assert.match(find('#researchState').textContent,/全部市场已关闭/)
  find('#monitorEnabled').click()
  find('#monitorEnabled').click()
  assert.equal(find('#monitorSave').disabled,true)
  find('#monitorUS').click()
  assert.equal(find('#monitorSave').disabled,false)
})

test('market-only edits detect other windows and reload the current server selection',async t=>{
  const {find,requests,tick}=app(t)
  const initialMarkets={...settings,markets:{CN:true,HK:false,US:false}}
  requests[0].reply({settings:initialMarkets})
  await setImmediate()
  find('#monitorHK').click()
  tick(30000)
  const newer={revision:2,settings:{...settings,markets:{CN:true,HK:false,US:true}}}
  requests[1].reply(newer)
  await setImmediate()
  assert.equal(find('#monitorHK').checked,true)
  assert.equal(find('#monitorUS').checked,false)
  assert.equal(find('#monitorSave').disabled,true)
  assert.match(find('#monitorNotice').textContent,/重载/)
  find('#monitorReset').click()
  requests[2].reply(newer)
  await setImmediate()
  assert.equal(find('#monitorHK').checked,false)
  assert.equal(find('#monitorUS').checked,true)
  assert.equal(find('#monitorSave').disabled,true)
})

test('a conflicting revision requires an explicit reset instead of overwriting another window',async t=>{
  const {find,requests}=app(t)
  requests[0].reply()
  await setImmediate()
  find('#monitorEnabled').click()
  find('#monitorSave').click()
  requests[1].reject({status:409})
  await setImmediate()
  assert.equal(find('#monitorSave').disabled,true)
  assert.equal(find('#monitorReset').hidden,false)
  find('#monitorReset').click()
  requests[2].reply({revision:2,settings:{...settings,rise:3}})
  await setImmediate()
  assert.equal(find('#monitorEnabled').checked,false)
  assert.equal(find('#monitorRise').value,'3')
  assert.equal(find('#monitorReset').hidden,true)
})

test('a simulated test never enables scans and its status survives closing and reopening',async t=>{
  const {find,requests,tick,jobs,actions}=app(t)
  requests[0].reply()
  await setImmediate()
  find('#monitorTest').click()
  assert.deepEqual(requests[1].body,{op:'test'})
  requests[1].reply({testDue:now+30})
  await setImmediate()
  assert.match(find('#monitorTestState').textContent,/10:30:30/)
  assert.equal(find('#monitorTest').disabled,true)
  tick(3000)
  find('#eventsToggle').click()
  assert.equal(requests[2].signal.aborted,true)
  assert.equal(find('#monitor').hidden,true)
  assert.equal(actions.at(-1),'resume')
  assert.equal(jobs.size,0)
  find('#researchToggle').click()
  find('#researchMonitorTab').click()
  requests[3].reply({test:{...item,id:10,stamp:now+30},signals:[],totalCount:0,activeCount:0})
  await setImmediate()
  requests[2].reply()
  await setImmediate()
  assert.match(find('#monitorTestState').textContent,/已生成/)
  assert.equal(find('#monitorSignals').hidden,true)
  assert.equal(find('#monitorEnabled').checked,false)
  find('#researchRefresh').click()
  requests[4].reply({test:{missed:true}})
  await setImmediate()
  assert.match(find('#monitorTestState').textContent,/已超时/)
  assert.equal(find('#monitorTest').disabled,false)
  find('#researchClose').click()
  assert.equal(jobs.size,0)
})

test('failed loads show local feedback without provider or storage details',async t=>{
  const {find,requests}=app(t)
  requests[0].reject(new Error('internal'))
  await setImmediate()
  assert.match(find('#researchError').textContent,/刷新重试/)
  assert.doesNotMatch(find('#researchError').textContent,/internal/)
  find('#researchRefresh').click()
  requests[1].reply({error:'目录暂不可用'})
  await setImmediate()
  assert.equal(find('#researchError').textContent,'目录暂不可用')
  assert.equal(find('#monitorContent').hidden,false)
})

test('the local panel keeps chart, events and monitor mutually exclusive and opens an unheld candidate by ID',async t=>{
  const read=file=>readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
  const html=read('panel.html')
    .replace('<!-- portfolio-analysis -->',()=>read('analysis.html'))
    .replace('<!-- event-center -->',()=>read('event_center.html'))
    .replace('<!-- research-center -->',()=>page)
  const dom=new JSDOM(html,{url:'https://example.invalid/'+'a'.repeat(32)+'/',pretendToBeVisual:true,runScripts:'outside-only'})
  const w=dom.window
  t.after(()=>w.close())
  const find=selector=>w.document.querySelector(selector)
  const requests=[],response=data=>({ok:true,json:async()=>data})
  w.matchMedia=()=>({matches:false})
  w.fetch=async url=>{
    if(url.endsWith('/sources'))return response({auto:'自动'})
    if(url.endsWith('/accounts'))return response([{id:'demo',enabled:true,name:'测试券商',items:[],as_of:null}])
    if(url.endsWith('/monitor'))return response(initial)
    if(url.includes('/initial?'))requests.push(new URL(url,w.location.href).searchParams)
    return response({structuredContent:{}})
  }
  w.eval([...w.document.scripts].map(script=>script.textContent).join('\n'))
  await setImmediate()
  find('#eventsToggle').click()
  find('#researchToggle').click()
  find('#researchMonitorTab').click()
  await setImmediate()
  assert.equal(find('#monitor').hidden,false)
  assert.equal(find('#eventCenter').hidden,true)
  find('#monitorSignals td:last-child button').click()
  await setImmediate()
  assert.equal(find('#monitor').hidden,true)
  assert.equal(w.document.body.classList.contains('analyzing'),false)
  assert.equal(requests[0].get('signal'),String(item.id))
  assert.equal(requests[0].get('symbol'),item.symbol)
  assert.equal(requests[0].get('event'),null)
  const frame=find('iframe').contentWindow, messages=[]
  frame.postMessage=message=>messages.push(message)
  w.dispatchEvent(new w.MessageEvent('message',{source:frame,data:{method:'ui/notifications/initialized'}}))
  find('#researchToggle').click()
  find('#researchMonitorTab').click()
  await setImmediate()
  find('#monitorSignals td:first-child button').click()
  assert.equal(requests.length,1)
  assert.equal(messages.at(-1).method,'portfolio/open-candidate')
  assert.equal(messages.at(-1).params.symbol,item.symbol)
})

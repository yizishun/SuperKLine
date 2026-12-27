import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const read=file=>readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
const html=read('panel.html')
  .replace('<!-- portfolio-analysis -->',()=>read('analysis.html'))
  .replace('<!-- event-center -->',()=>read('event_center.html'))
const hk={id:'1'.repeat(32),symbol:'00001.HK',name:'示例港股',title:'新产品',keywords:'研发',archived:false,
  updated:100,count:1,last:Date.UTC(2026,1,1,19,30)/1000,latestTitle:'产品发布'}
const us={...hk,id:'2'.repeat(32),symbol:'TEST.US',name:'Example <img>',title:'年报<script>',keywords:'年度业绩',
  updated:50,count:2,last:hk.last+60,latestTitle:'营收增长 <img src=x>'}
const cn={...hk,id:'3'.repeat(32),symbol:'000001.XSHE',name:'',archived:true,count:0,last:null,latestTitle:''}
const defaults={enabled:false,limit:20,used:0,status:'off',model:'测试模型',active:0,
  lastRun:null,nextRun:null,running:false,unavailable:0}

async function app(t){
  const dom=new JSDOM(html,{url:'https://example.invalid/'+'a'.repeat(32)+'/',pretendToBeVisual:true,runScripts:'outside-only'})
  const w=dom.window
  t.after(()=>w.close())
  const find=selector=>w.document.querySelector(selector)
  const requests=[],initial=[]
  w.matchMedia=()=>({matches:false})
  const response=data=>({ok:true,json:async()=>data})
  w.fetch=async(url,opts)=>{
    if(url.endsWith('/sources'))return response({auto:'自动'})
    if(url.endsWith('/event-badges'))return response({ok:true,unread:0,pending:0})
    if(url.endsWith('/accounts'))return response([{id:'demo',enabled:true,name:'测试券商',items:[],as_of:null}])
    if(url.includes('/initial?')){
      initial.push(new URL(url,w.location.href).searchParams)
      return response({structuredContent:{}})
    }
    if(url.includes('/book?'))return response({})
    return new Promise((resolve,reject)=>requests.push({url,opts,reject,
      reply:(events=[hk,us,cn],tracking={})=>resolve(response({structuredContent:{ok:true,events,tracking:{...defaults,...tracking}}})),
      fail:()=>resolve(response({structuredContent:{ok:false,error:'storage'}}))}))
  }
  w.eval([...w.document.scripts].map(el=>el.textContent).join('\n'))
  await setImmediate()
  assert.equal(requests.length,0)
  find('#eventsToggle').click()
  return {find,w,requests,initial}
}

test('events span listings without holdings, sort by publication and search locally',async t=>{
  const {find,w,requests}=await app(t)
  assert.match(requests[0].url,/\/action\?/)
  assert.deepEqual(JSON.parse(requests[0].opts.body),{action:'news_events',arguments:{op:'list'}})
  requests[0].reply()
  await setImmediate()
  assert.equal(find('#eventCenter').hidden,false)
  assert.equal(find('#eventsToggle').getAttribute('aria-expanded'),'true')
  assert.match(find('#eventCenterCount').textContent,/2 只股票 · 2 个事件 · 北京时间/)
  const first=find('#eventCenter tbody tr')
  assert.match(first.textContent,/年报<script>.*Example <img>.*2 篇.*营收增长/)
  assert.equal(first.querySelector('time').textContent,'2026-02-02 03:31')
  assert.equal(find('#eventCenter tbody :is(script,img)'),null)
  const search=find('#eventSearch')
  for(const [term,title] of [['示例','新产品'],['研发','新产品'],['TEST.us 年报','年报<script>'],['营收','年报<script>']]){
    search.value=term
    search.dispatchEvent(new w.Event('input'))
    assert.equal(find('#eventCenter tbody').rows.length,1)
    assert.equal(find('#eventCenter tbody button').textContent,title)
  }
  search.value='000001'
  search.oninput()
  assert.match(find('#eventCenterStatus').textContent,/没有匹配/)
  find('#eventArchived').click()
  assert.equal(find('#eventArchived').getAttribute('aria-pressed'),'true')
  assert.match(find('#eventCenter tbody').textContent,/000001.XSHE.*0 篇.*尚未关联报道/)
  assert.equal(find('#eventCenter td:last-child button:last-child').disabled,true)
  assert.equal(requests.length,1)
})

test('opening a timeline starts the chart for a non-held security, K line reuses the initialized frame',async t=>{
  const {find,w,requests,initial}=await app(t)
  requests[0].reply([hk])
  await setImmediate()
  find('#eventCenter td:last-child button').click()
  await setImmediate()
  assert.equal(find('#eventCenter').hidden,true)
  assert.equal(w.document.body.classList.contains('analyzing'),false)
  assert.equal(initial[0].get('event'),hk.id)
  assert.equal(initial[0].get('symbol'),hk.symbol)
  const frame=find('iframe').contentWindow
  const messages=[]
  frame.postMessage=msg=>messages.push(msg)
  w.dispatchEvent(new w.MessageEvent('message',{source:frame,data:{method:'ui/notifications/initialized'}}))
  find('#eventsToggle').click()
  requests[1].reply([{...cn,count:1,last:hk.last,latestTitle:'旧公告'}])
  await setImmediate()
  find('#eventArchived').click()
  find('#eventCenter td:last-child button:last-child').click()
  assert.equal(initial.length,1)
  assert.deepEqual(JSON.parse(JSON.stringify(messages)),[hk,cn].map(({id,symbol,name},i)=>({
    method:'portfolio/open-event',params:{id,symbol,name,chart:Boolean(i)}
  })))
})

test('switching pages cancels pending loads and never hides another open page',async t=>{
  const {find,w,requests}=await app(t)
  find('#analysisToggle').click()
  assert.equal(requests[0].opts.signal.aborted,true)
  assert.equal(find('#eventCenter').hidden,true)
  assert.equal(find('#analysis').hidden,false)
  w.portfolioEventCenter.close()
  assert.equal(w.document.body.classList.contains('analyzing'),true)
  find('#eventsToggle').click()
  assert.equal(find('#analysis').hidden,true)
  requests[1].reply([hk])
  await setImmediate()
  requests[0].reply([us])
  await setImmediate()
  assert.equal(find('#eventCenter tbody button').textContent,hk.title)
  find('#eventCenterClose').click()
  assert.equal(find('#eventsToggle').getAttribute('aria-expanded'),'false')
  assert.equal(w.document.body.classList.contains('analyzing'),false)
})

test('refresh retries local failures and shows guidance for empty lists',async t=>{
  const {find,requests}=await app(t)
  requests[0].reject(new Error('private detail'))
  await setImmediate()
  assert.match(find('#eventCenterStatus').textContent,/刷新重试/)
  assert.doesNotMatch(find('#eventCenterStatus').textContent,/private/)
  find('#eventCenterRefresh').click()
  assert.equal(find('#eventCenterRefresh').disabled,true)
  requests[1].reply([])
  await setImmediate()
  assert.match(find('#eventCenterStatus').textContent,/资讯/)
  find('#eventArchived').click()
  assert.match(find('#eventCenterStatus').textContent,/暂无已归档/)
  find('#eventsToggle').click()
  assert.equal(find('#eventCenter').hidden,true)
})

test('AI settings require explicit save and validate the daily limit before sending',async t=>{
  const {find,requests}=await app(t)
  requests[0].reply([{...hk,auto:true}],{active:1,used:3})
  await setImmediate()
  const enabled=find('#eventAIEnabled'),limit=find('#eventAILimit'),save=find('#eventAISave')
  assert.equal(enabled.checked,false)
  assert.equal(limit.value,'20')
  assert.equal(save.disabled,true)
  assert.match(find('#eventAIHelp').textContent,/关注问题.*全文.*测试模型.*个人敏感信息/)
  assert.match(find('#eventAIUsage').textContent,/3 . 20 次/)
  assert.match(find('#eventCenter tbody').textContent,/自动追踪已暂停/)
  enabled.click()
  assert.equal(save.disabled,false)
  for(const value of ['0','-1','201','1.5','']){
    limit.value=value
    limit.oninput()
    save.click()
    assert.match(find('#eventAINotice').textContent,/1 至 200/)
    assert.equal(requests.length,1)
  }
  limit.value='12'
  limit.oninput()
  save.click()
  save.click()
  assert.equal(requests.length,2)
  assert.deepEqual(JSON.parse(requests[1].opts.body),{action:'news_events',arguments:{op:'settings',enabled:true,limit:12}})
  assert.equal(enabled.disabled,true)
  requests[1].reply([],{enabled:true,limit:12,used:3,status:'running',running:true,active:1})
  await setImmediate()
  assert.equal(enabled.disabled,false)
  assert.equal(save.disabled,true)
  assert.match(find('#eventAINotice').textContent,/已保存/)
  assert.match(find('#eventAIUsage').textContent,/3 . 12 次/)
  assert.match(find('#eventAIState').textContent,/检查中/)
  assert.doesNotMatch(find('#eventCenter tbody').textContent,/已暂停/)
  enabled.click()
  save.click()
  assert.equal(JSON.parse(requests[2].opts.body).arguments.enabled,false)
  requests[2].reply([],{limit:12,active:1,used:3})
  await setImmediate()
  assert.match(find('#eventAIState').textContent,/关闭/)
})

test('refresh preserves unsaved settings, reports quota and safely handles failed saves',async t=>{
  const {find,requests}=await app(t)
  const live={enabled:true,used:20,status:'quota',active:1,lastRun:hk.last,nextRun:hk.last+600,unavailable:2}
  requests[0].reply([hk],live)
  await setImmediate()
  assert.match(find('#eventAIState').textContent,/额度已用完/)
  assert.match(find('#eventAITimes').textContent,/上次检查 \d.*下次检查 \d/)
  assert.match(find('#eventAIMissing').textContent,/2 篇未获取全文/)
  const limit=find('#eventAILimit'),save=find('#eventAISave')
  limit.value='100'
  limit.oninput()
  find('#eventCenterRefresh').click()
  requests[1].reply([hk],{...live,status:'source',used:10,model:'模型<img src=x>'})
  await setImmediate()
  assert.equal(limit.value,'100')
  assert.equal(save.disabled,false)
  assert.match(find('#eventAIState').textContent,/资讯源不可用/)
  assert.equal(find('#eventAI img'),null)
  assert.match(find('#eventAIUsage').textContent,/10 . 20 次/)
  save.click()
  requests[2].fail()
  await setImmediate()
  assert.equal(save.disabled,false)
  assert.equal(limit.value,'100')
  assert.match(find('#eventAINotice').textContent,/未保存/)
  save.click()
  requests[3].reject(new Error('private detail'))
  await setImmediate()
  assert.doesNotMatch(find('#eventAINotice').textContent,/private/)
  assert.match(find('#eventAINotice').textContent,/核对/)
  save.click()
  find('#eventCenterClose').click()
  find('#eventsToggle').click()
  requests[5].reply([hk],{model:''})
  await setImmediate()
  requests[4].reply([hk],{...live,limit:100})
  await setImmediate()
  assert.equal(limit.value,'20')
  assert.match(find('#eventAIState').textContent,/未配置模型/)
  assert.equal(find('#eventAIEnabled').disabled,false)
})

test('unread and candidate filters are local, archived rows omit automation, counters open timelines',async t=>{
  const {find,requests,initial}=await app(t)
  requests[0].reply([{...hk,auto:true,unread:2,pending:0},{...us,auto:false,unread:0,pending:1},
    {...cn,auto:true,unread:3,pending:4}],{enabled:true,active:1,status:'ok'})
  await setImmediate()
  const filter=find('#eventFilter')
  filter.value='unread'
  filter.onchange()
  assert.equal(find('#eventCenter tbody').rows.length,1)
  assert.match(find('#eventCenter .updates').textContent,/自动追踪.*2 未读/)
  find('#eventArchived').click()
  assert.equal(filter.hidden,true)
  assert.equal(find('#eventCenter .updates'),null)
  assert.equal(find('#eventCenter tbody').rows.length,1)
  find('#eventTracking').click()
  filter.value='pending'
  filter.onchange()
  assert.match(find('#eventCenter .updates').textContent,/手动追踪.*1 待确认/)
  assert.equal(requests.length,1)
  find('#eventCenter .updates button').click()
  await setImmediate()
  assert.equal(initial[0].get('event'),us.id)
})

test('while monitoring, a late background poll cannot replace a saved limit or resume a closed page',async t=>{
  const {find,requests,w}=await app(t)
  const ticks=new Map()
  let serial=0
  w.setTimeout=(fn,ms)=>{
    const id=++serial
    ticks.set(id,{fn,ms})
    return id
  }
  w.clearTimeout=id=>ticks.delete(id)
  requests[0].reply([hk],{enabled:true,running:true,active:1})
  await setImmediate()
  const [id,scheduled]=[...ticks].find(([,job])=>job.ms===10000)
  ticks.delete(id)
  scheduled.fn()
  assert.equal(requests.length,2)
  const limit=find('#eventAILimit')
  limit.value='25'
  limit.oninput()
  find('#eventAISave').click()
  assert.equal(requests[1].opts.signal.aborted,true)
  requests[2].reply([],{enabled:true,limit:25,active:1,status:'idle'})
  await setImmediate()
  requests[1].reply([us],{enabled:true,limit:20,active:1})
  await setImmediate()
  assert.equal(limit.value,'25')
  assert.equal(find('#eventCenter tbody button').textContent,hk.title)
  assert.ok([...ticks.values()].some(job=>job.ms===30000))
  find('#eventCenterClose').click()
  assert.equal([...ticks.values()].some(job=>job.ms===30000),false)
})

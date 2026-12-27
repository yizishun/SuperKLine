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
    if(url.endsWith('/accounts'))return response([{id:'demo',enabled:true,name:'测试券商',items:[],as_of:null}])
    if(url.includes('/initial?')){
      initial.push(new URL(url,w.location.href).searchParams)
      return response({structuredContent:{}})
    }
    if(url.includes('/book?'))return response({})
    return new Promise((resolve,reject)=>requests.push({url,opts,reject,
      reply:(events=[hk,us,cn])=>resolve(response({structuredContent:{ok:true,events}}))}))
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

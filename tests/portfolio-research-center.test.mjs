import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import { JSDOM } from 'jsdom'

const read=file=>readFileSync(new URL('../portfolio/'+file,import.meta.url),'utf8')
const page=read('research_center.html')
const now=Date.UTC(2026,1,1,16,5)/1000
const code='600000.XSHG'
const settings={enabled:true,limit:30,reserve:6,screen:true,screenLimit:20}
const stats={calls:8,urgentCalls:1,normalCalls:7,remaining:22,normalRemaining:17,queued:3,running:1,
  success:5,failed:2,dropped:4,merged:11,expired:3,screenCalls:2,screenSelected:6,screenRejected:1,
  screenFailed:0,signals:20,news:2,skip:2,watch:2,review:1,dropReasons:[{reason:'过期',count:3},{reason:'<img>',count:1}]}
const done={id:10,symbol:code,name:'测试证券 <img>',market:'CN',priority:'P1',kind:'mixed',status:'done',
  reason:'短线异动',message:'',created:now-600,started:now-500,finished:now-100,expires:now+1200,conclusion:'watch',summary:'测试摘要'}
const items=[done,{...done,id:9,name:'样例',symbol:'00001.HK',kind:'news',status:'dropped',message:'新闻过期',summary:'',conclusion:''}]
const initial={now,revision:1,settings,stats,status:'已开启',error:'',items,selectedId:0}
const report={summary:'测试摘要',conclusion:'watch',analysis:'观察数据 <script>',risks:'估值回落',followUp:'等待公告',model:'gpt-6.3-astra',reasoningEffort:'medium',
  sources:[{title:'原文 <i>',url:'https://example.org/a'},{title:'脚本',url:'javascript:alert(1)'},
    {title:'隐蔽地址',url:'https://fake.org@example.org/a'},{title:'本机',url:'https://127.0.0.1/a'}],
  webSearches:4,mcpCalls:2,inputTokens:500,outputTokens:130}
const detail={item:done,report,leads:[{kind:'market',title:'上涨',stamp:now-600,price:15,change:6,source:'测试'}]}

function app(t){
  const controls=['research','monitor','analysis','events'].map(name=>'<button id="'+name+'Toggle"></button>').join('')
  const dom=new JSDOM(controls+page,{runScripts:'outside-only',pretendToBeVisual:true})
  const w=dom.window
  t.after(()=>w.close())
  const find=s=>w.document.querySelector(s)
  const requests=[],actions=[],jobs=new Map()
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
    portfolioAnalysis:{close:()=>actions.push('analysis')},portfolioEventCenter:{close:()=>actions.push('events')},
    portfolioMonitor:{close:()=>actions.push('monitor')},openResearchChart:item=>actions.push(item.symbol),
    dialog:{open:false},list:{matches:()=>false},
    api:(path,body,signal)=>new Promise((ok,reject)=>requests.push({path,body:body&&JSON.parse(body),signal,
      reply:(patch={})=>ok({...initial,...patch}),reject}))
  })
  w.eval(find('script').textContent)
  const change=(selector,value)=>{
    const input=find(selector)
    input.value=value
    input.dispatchEvent(new w.Event('input'))
  }
  return {w,find,requests,actions,tick,jobs,change}
}

test('today totals count calls, drops, merged leads and separate screening; switches do not call models',async t=>{
  const {find,requests,actions,jobs}=app(t)
  find('#researchToggle').click()
  assert.deepEqual(actions,['analysis','events','monitor','pause'])
  assert.equal(requests[0].path,'research')
  assert.equal(requests[0].body,null)
  requests[0].reply()
  await setImmediate()
  assert.match(find('#researchDate').textContent,/2026-02-02/)
  assert.equal(find('#researchQueue').textContent,'当前排队 3 · 研究中 1')
  assert.deepEqual([...find('#researchMetrics').querySelectorAll('dd')].map(el=>el.textContent),['8 / 30','5','2','4','11','2 / 20'])
  assert.match(find('#researchBreakdown').textContent,/过期 3/)
  assert.match(find('#researchBreakdown').textContent,/普通剩余 17/)
  assert.equal(find('#researchCenter img'),null)
  find('#researchFilter').value='dropped'
  find('#researchFilter').onchange()
  assert.equal(find('#researchTable tbody').rows.length,1)
  assert.match(find('#researchTable tbody').textContent,/新闻过期/)
  find('#researchKind').value='manual'
  find('#researchKind').onchange()
  assert.equal(find('#researchTable').hidden,true)
  assert.equal(requests[1].path,'research?status=dropped')
  assert.equal(requests[1].signal.aborted,true)
  assert.equal(requests[2].path,'research?status=dropped&kind=manual')
  assert.equal(requests[2].body,null)
  find('#monitorToggle').click()
  assert.equal(find('#researchCenter').hidden,true)
  assert.equal(actions.at(-1),'resume')
  assert.equal(jobs.size,0)
})

test('server filters can find older reports outside the latest batch, also after saving settings',async t=>{
  const {w,find,requests,change}=app(t)
  w.portfolioResearch.open(code)
  requests[0].reply({items:[]})
  await setImmediate()
  find('#researchFilter').value='done'
  find('#researchFilter').onchange()
  find('#researchKind').value='mixed'
  find('#researchKind').onchange()
  const path='research?symbol='+code+'&status=done&kind=mixed'
  assert.equal(requests[2].path,path)
  requests[2].reply({items:[done]})
  requests[1].reply({items:[]})
  await setImmediate()
  assert.match(find('#researchTable tbody').textContent,/测试摘要/)
  change('#researchScreenLimit',60)
  find('#researchSave').click()
  requests[3].reply({items:[]})
  await setImmediate()
  assert.equal(requests[4].path,path)
  assert.equal(requests[4].body,null)
  requests[4].reply({items:[done],revision:2,settings:{...settings,screenLimit:60}})
  await setImmediate()
  assert.match(find('#researchTable tbody').textContent,/测试摘要/)
  assert.equal(find('#researchSave').disabled,true)
})

test('preserves edited values across refresh, checks limits, saves once and recovers stale revisions',async t=>{
  const {find,requests,tick,change}=app(t)
  find('#researchToggle').click()
  requests[0].reply()
  await setImmediate()
  const save=find('#researchSave')
  for(const [key,bad] of [['Limit',[0,201,1.2]],['Reserve',[-1,30,2.2]],['ScreenLimit',[0,300,1.1]]]){
    const selector='#research'+key,old=find(selector).value
    for(const value of bad){
      change(selector,value)
      save.click()
      assert.match(find('#researchNotice').textContent,/须为/)
      assert.equal(requests.length,1)
    }
    change(selector,old)
  }
  change('#researchLimit',40)
  find('#researchScreen').click()
  assert.equal(find('#researchRun').disabled,true)
  tick(5000)
  requests[1].reply()
  await setImmediate()
  assert.equal(find('#researchLimit').value,'40')
  tick(5000)
  save.click()
  save.click()
  assert.equal(requests[2].signal.aborted,true)
  assert.equal(requests.length,4)
  assert.deepEqual(requests[3].body,{op:'settings',revision:1,settings:{...settings,limit:40,screen:false}})
  requests[2].reply({revision:2})
  requests[3].reject({status:409})
  await setImmediate()
  assert.equal(save.disabled,true)
  assert.equal(find('#researchReset').hidden,false)
  find('#researchReset').click()
  requests[4].reply({revision:2,settings:{...settings,limit:70}})
  await setImmediate()
  assert.equal(find('#researchLimit').value,'70')
  find('#researchEnabled').click()
  save.click()
  requests[5].reply({revision:3,settings:{...settings,enabled:false}})
  await setImmediate()
  assert.equal(find('#researchRun').disabled,true)
  assert.match(find('#researchCost').textContent,/开启自动研究/)
})

test('symbol-only lookup never starts a task; explicit run spends ordinary budget once and tracks result',async t=>{
  const {w,find,requests,change,tick,jobs}=app(t)
  w.portfolioResearch.open(code)
  assert.equal(requests[0].path,'research?symbol='+code)
  requests[0].reply({items:[]})
  await setImmediate()
  assert.match(find('#researchCost').textContent,/1 次/)
  change('#researchSymbol','600000')
  find('#researchRun').click()
  assert.equal(requests.length,1)
  assert.match(find('#researchFeedback').textContent,/交易所/)
  change('#researchSymbol',' 600000.sh ')
  find('#researchSymbol').dispatchEvent(new w.KeyboardEvent('keydown',{key:'Enter'}))
  assert.equal(requests[1].body,null)
  assert.equal(requests[1].path,'research?symbol='+code)
  requests[1].reply({items:[done]})
  await setImmediate()
  find('#researchRun').click()
  find('#researchRun').click()
  assert.equal(requests.length,3)
  assert.deepEqual(requests[2].body,{op:'run',symbol:code})
  requests[2].reply({selectedId:10})
  await setImmediate()
  assert.equal(requests[3].path,'research?id=10')
  requests[3].reply({...detail,item:{...done,status:'running',finished:0},report:null})
  await setImmediate()
  assert.match(find('#researchArticle').textContent,/研究中/)
  tick(5000)
  requests[4].reply(detail)
  await setImmediate()
  assert.equal(jobs.size,0)
  assert.match(find('#researchArticle').textContent,/测试摘要/)
  find('#researchBack').click()
  assert.equal(requests[5].path,'research?symbol='+code)
  requests[5].reply({stats:{...stats,normalRemaining:0}})
  await setImmediate()
  assert.equal(find('#researchRun').disabled,true)
  assert.match(find('#researchCost').textContent,/普通额度/)
})

test('report and evidence are text-only, links show external hosts and active report follows its job id',async t=>{
  const {w,find,requests,actions}=app(t)
  w.portfolioResearch.open(code,10)
  requests[0].reply(detail)
  await setImmediate()
  const article=find('#researchArticle')
  assert.match(article.textContent,/观察数据 <script>/)
  assert.match(article.textContent,/GPT-6.3 Astra · 中等/)
  assert.match(article.textContent,/估值回落/)
  assert.match(article.textContent,/等待公告/)
  assert.match(article.textContent,/\+6.00%/)
  assert.match(article.textContent,/联网搜索 4/)
  assert.equal(article.querySelector('script,i'),null)
  assert.equal(article.querySelectorAll('a').length,1)
  assert.equal(article.querySelector('a').target,'_blank')
  assert.equal(article.querySelector('a').rel,'noopener noreferrer')
  assert.match(article.textContent,/example.org/)
  find('#researchChart').click()
  assert.deepEqual(actions.slice(-1),[code])
  find('#researchSame').click()
  assert.equal(requests[1].path,'research?symbol='+code)
  requests[1].reply({items:[done]})
  await setImmediate()
  find('#researchTable td:last-child button').click()
  assert.equal(requests[2].path,'research?id=10')
  find('#researchBack').click()
  assert.equal(requests[2].signal.aborted,true)
  requests[2].reply(detail)
  requests[3].reply({items:[]})
  await setImmediate()
  assert.equal(find('#researchArticle').textContent,'')
  assert.equal(find('#researchList').hidden,false)
})

test('network problems do not disclose raw errors or re-submit a billable task',async t=>{
  const {w,find,requests,tick}=app(t)
  w.portfolioResearch.open(code)
  requests[0].reject(new Error('internal path'))
  await setImmediate()
  assert.doesNotMatch(find('#researchError').textContent,/internal/)
  find('#researchRefresh').click()
  requests[1].reply()
  await setImmediate()
  find('#researchRun').click()
  requests[2].reject(new Error('internal path'))
  await setImmediate()
  assert.match(find('#researchFeedback').textContent,/刷新核对/)
  tick(5000)
  assert.equal(requests[3].body,null)
  w.portfolioResearch.close()
  assert.equal(requests[3].signal.aborted,true)
})

test('research shares panel navigation, closes other views and opens a non-held report chart by record id',async t=>{
  const html=read('panel.html')
    .replace('<!-- portfolio-analysis -->',()=>read('analysis.html'))
    .replace('<!-- event-center -->',()=>read('event_center.html'))
    .replace('<!-- monitor -->',()=>read('monitor.html'))
    .replace('<!-- research-center -->',()=>page)
  const dom=new JSDOM(html,{url:'https://example.invalid/'+'a'.repeat(32)+'/',pretendToBeVisual:true,runScripts:'outside-only'})
  const w=dom.window
  t.after(()=>w.close())
  const find=s=>w.document.querySelector(s)
  const requests=[],response=data=>({ok:true,json:async()=>data})
  w.matchMedia=()=>({matches:false})
  w.fetch=async url=>{
    if(url.endsWith('/sources'))return response({auto:'自动'})
    if(url.endsWith('/accounts'))return response([{id:'demo',enabled:true,name:'测试券商',items:[],as_of:null}])
    if(url.endsWith('/research'))return response(initial)
    if(url.endsWith('/research?id=10'))return response(detail)
    if(url.includes('/initial?'))requests.push(new URL(url,w.location.href).searchParams)
    return response({structuredContent:{}})
  }
  w.eval([...w.document.scripts].map(script=>script.textContent).join('\n'))
  await setImmediate()
  find('#monitorToggle').click()
  find('#researchToggle').click()
  await setImmediate()
  assert.equal(find('#monitor').hidden,true)
  assert.equal(find('#researchCenter').hidden,false)
  find('#researchTable td:last-child button').click()
  await setImmediate()
  find('#researchChart').click()
  await setImmediate()
  assert.equal(find('#researchCenter').hidden,true)
  assert.equal(requests[0].get('research'),String(done.id))
  assert.equal(requests[0].get('symbol'),code)
})
